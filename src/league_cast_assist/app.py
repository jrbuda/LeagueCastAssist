from __future__ import annotations

import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from league_cast_assist.config import can_save, config_dir
from league_cast_assist.logging_config import configure_logging
from league_cast_assist.resources import app_icon_path
from league_cast_assist.single_instance import SingleInstance
from league_cast_assist.ui.main_window import MainWindow
from league_cast_assist.ui.theme import APP_STYLESHEET
from league_cast_assist.ui.threads import KeptThread


def main() -> int:
    configure_logging()

    app = QApplication(sys.argv)
    app.setApplicationName("LeagueCastAssist")
    app.setOrganizationName("LeagueCastAssist")
    # Application-level styling keeps detached pages themed.
    app.setStyleSheet(APP_STYLESHEET)
    icon_path = app_icon_path()
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    instance = SingleInstance()
    if not instance.first:
        if not instance.other_answered:
            QMessageBox.warning(
                None,
                "LeagueCastAssist is already running",
                "LeagueCastAssist is already running, but it does not answer. "
                "Close it in the Task Manager and start it again.",
            )
        return 0
    if not can_save():
        QMessageBox.warning(
            None,
            "LeagueCastAssist cannot save here",
            f"Windows does not let LCA save anything in this folder:\n{config_dir()}\n\n"
            "Close LCA, move it to a folder of its own (for example in Documents), and start "
            "it there. Otherwise it asks everything again each time.",
        )

    window = MainWindow()
    window.show()
    instance.asked_to_show.connect(window.come_to_front)

    code = app.exec()
    KeptThread.wait_for_all(3000)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
