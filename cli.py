"""
Headless import: `--import FILE... [--check]`.

Prints one JSON document on stdout. Source files are never moved or deleted.
"""
import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import db
import maplist
import wad_importer


def _digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Library:
    """Content index of every WAD/PK3 referenced by the library DB."""

    def __init__(self):
        self._by_size = {}  # size -> [[path, digest or None, wad_id]]
        if not os.path.isfile(db.DB_PATH):
            return
        # Read-only, so that --check changes nothing
        conn = sqlite3.connect(Path(db.DB_PATH).as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        with contextlib.closing(conn):
            for row in conn.execute("SELECT * FROM wads"):
                extra = row["extra_wads"] if "extra_wads" in row.keys() else None
                for path in [row["filepath"], *(extra or "").split("\n")]:
                    if os.path.isfile(path):
                        self.add(path, row["id"])

    def add(self, path, wad_id, digest=None):
        self._by_size.setdefault(os.path.getsize(path), []).append([path, digest, wad_id])

    def find(self, path, digest):
        """Return (library_path, wad_id) of a file with the same content, or None."""
        # Only files of the same size are ever hashed
        for item in self._by_size.get(os.path.getsize(path), []):
            item[1] = item[1] or _digest(item[0])
            if item[1] == digest:
                return item[0], item[2]
        return None


def _wad(name, status, reason=None, wad_id=None):
    return {"name": name, "status": status, "reason": reason, "id": wad_id}


def _register(result):
    """Add an import result to the DB, removing the copied files if that fails."""
    wad = None
    try:
        wad = wad_importer.add_to_library(result)
        if not wad:
            raise RuntimeError(f"library already has an entry for {result['filepath']}")
        # Same as the GUI's default answer for a WAD with no maps
        if not (result.get("map_list") or "").strip():
            db.set_gameplay_mod(wad["id"], True)
    except Exception:
        if wad:
            db.delete_wad(wad["id"])
        shutil.rmtree(os.path.dirname(result["filepath"]), ignore_errors=True)
        raise
    return wad["id"]


def _import_single(path, library, check):
    name = os.path.basename(path)
    digest = _digest(path)
    found = library.find(path, digest)
    if found:
        return [_wad(name, "duplicate", f"same content as {found[0]}", found[1])]
    if check:
        library.add(path, None, digest)
        return [_wad(name, "new")]
    result = wad_importer.import_file(path)[0]
    wad_id = _register(result)
    library.add(result["filepath"], wad_id, digest)
    return [_wad(name, "imported", wad_id=wad_id)]


def _import_zip(path, library, check):
    zip_base = os.path.splitext(os.path.basename(path))[0]
    tmp_parent = None if check else wad_importer.WAD_DIR
    with tempfile.TemporaryDirectory(prefix="_extract_", dir=tmp_parent) as tmp:
        wads, new, linked, seen = [], [], [], {}
        for src in sorted(wad_importer.extract_zip(path, tmp)):
            name = os.path.relpath(src, tmp)
            digest = _digest(src)
            found = library.find(src, digest)
            if found:
                # No id: seen earlier in this --check run, not in the library
                where = found[0] if found[1] else "an earlier input"
                wads.append(_wad(name, "duplicate", f"same content as {where}", found[1]))
                if found[1]:
                    linked.append(found[0])
            elif digest in seen:
                wads.append(_wad(name, "duplicate", f"same content as {seen[digest]} in this archive"))
            else:
                seen[digest] = name
                wads.append(_wad(name, "new"))
                new.append((src, digest, wads[-1]))

        if not new:
            return wads
        if check:
            # Later inputs see these as duplicates. The digest is stored, so the
            # temp path is never read again
            for src, digest, _ in new:
                library.add(src, None, digest)
            return wads

        try:
            entry_dir, dests = wad_importer.install_zip_wads(tmp, zip_base, [n[0] for n in new])
            primary = wad_importer.pick_primary(zip_base, dests) or max(
                dests, key=lambda p: (bool(maplist.extract_maps(p)), os.path.getsize(p))
            )
            # WADs the library already has are not copied again, but the new
            # entry still loads them, so the release stays complete
            result = wad_importer.finalize_zip_primary(entry_dir, primary, dests + linked)
            wad_id = _register(result)
        except Exception as e:
            for _, _, wad in new:
                wad.update(status="error", reason=str(e))
            return wads

        for dest, (_, digest, wad) in zip(dests, new):
            library.add(dest, wad_id, digest)
            wad.update(status="imported", id=wad_id)
        return wads


def _process(path, library, check):
    entry = {"path": path, "status": "error", "code": None, "reason": None, "wads": []}
    ext = os.path.splitext(path)[1].lower()
    try:
        if not os.path.isfile(path):
            entry.update(code="not_found", reason="file not found")
        elif ext not in (".wad", ".pk3", ".zip"):
            entry.update(code="unsupported", reason="not a .wad, .pk3 or .zip file")
        else:
            if not check:
                wad_importer.ensure_wad_dir()
            importer = _import_zip if ext == ".zip" else _import_single
            entry["wads"] = importer(path, library, check)
            statuses = {w["status"] for w in entry["wads"]}
            if not statuses:
                entry.update(code="no_wads", reason="no WAD or PK3 files in archive")
            elif "error" in statuses:
                entry.update(code="failed", reason="one or more WADs could not be imported")
            else:
                entry["status"] = next(s for s in ("imported", "new", "duplicate") if s in statuses)
    except Exception as e:
        entry.update(code="failed", reason=str(e) or type(e).__name__)
    return entry


def run(argv):
    parser = argparse.ArgumentParser(prog="wad-evoker", allow_abbrev=False)
    parser.add_argument("--import", dest="files", nargs="+", action="extend",
                        required=True, metavar="FILE")
    parser.add_argument("--check", action="store_true",
                        help="report new/duplicate without changing anything")
    args = parser.parse_args(argv)
    paths = [os.path.abspath(p) for p in args.files]

    # Keep stdout for the JSON only
    with contextlib.redirect_stdout(sys.stderr):
        try:
            if not args.check:
                db.init_db()
            library = Library()
            files = [_process(p, library, args.check) for p in paths]
        except Exception as e:
            files = [{"path": p, "status": "error", "code": "failed",
                      "reason": f"cannot open library: {e}", "wads": []} for p in paths]

    ok = all(f["status"] != "error" for f in files)
    print(json.dumps({"check": args.check, "ok": ok, "files": files}, indent=2))
    return 0 if ok else 1
