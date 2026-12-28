import sys
import os

# Make sure local imports work regardless of where the script is invoked from
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Headless import: handled before any Qt import, so no window or display is needed
if __name__ == "__main__" and {"--import", "--check"} & set(sys.argv[1:]):
    import cli
    sys.exit(cli.run(sys.argv[1:]))

from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QIcon
from PyQt6.QtCore import Qt

import db
from ui.main_window import MainWindow


def main():
    # High-DPI support
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Wad Evoker")
    app.setOrganizationName("wad-evoker")

    # Init database
    db.init_db()

    window = MainWindow()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
