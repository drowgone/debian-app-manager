from PySide6.QtCore import QThread, Signal

from core.cleaner import (
    clean_apt_cache,
    clean_apt_autoremove,
    clean_apt_leftovers,
    clean_flatpak_unused,
    clean_journal_logs,
)

class CleanWorker(QThread):
    """
    Tizimni tozalash operatsiyalarini background'da bajaradi.
    Signals:
        progress: qaysi qadam bajarilayotgani haqida xabar beradi (str)
        finished_step: bitta qadam muvaffaqiyatli tugagani (bool, str)
        error_occurred: xatolik yuz berganda (str)
        finished_all: barcha belgilangan qadamlar tugaganda ()
    """
    progress = Signal(str)
    terminal_output = Signal(str)
    finished_step = Signal(bool, str)
    error_occurred = Signal(str)
    finished_all = Signal()

    def __init__(
        self,
        do_apt_cache: bool,
        do_apt_autoremove: bool,
        do_apt_leftovers: bool,
        do_flatpak: bool,
        do_journal: bool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.do_apt_cache = do_apt_cache
        self.do_apt_autoremove = do_apt_autoremove
        self.do_apt_leftovers = do_apt_leftovers
        self.do_flatpak = do_flatpak
        self.do_journal = do_journal

    def _log(self, text: str) -> None:
        self.terminal_output.emit(text)

    def run(self) -> None:
        steps = (
            (self.do_apt_cache, "APT cache", clean_apt_cache),
            (self.do_apt_autoremove, "APT autoremove", clean_apt_autoremove),
            (self.do_apt_leftovers, "APT configuration", clean_apt_leftovers),
            (self.do_flatpak, "Flatpak unused", clean_flatpak_unused),
            (self.do_journal, "Journal", clean_journal_logs),
        )
        try:
            for selected, name, function in steps:
                if not selected:
                    continue
                self.progress.emit(name)
                try:
                    success, msg = function(self._log)
                except Exception as exc:
                    success, msg = False, f"{name}: {exc}"
                self.finished_step.emit(success, msg)
                if not success:
                    self.error_occurred.emit(msg)
        finally:
            self.finished_all.emit()
