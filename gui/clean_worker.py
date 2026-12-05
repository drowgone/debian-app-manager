import os
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from core.script_residue import clean_script_residue, residue_locations
from gui.i18n import tr

from core.cleaner import (
    clean_apt_cache,
    clean_apt_autoremove,
    clean_apt_leftovers,
    clean_flatpak_unused,
    clean_journal_logs,
    cleanup_free_space,
)

class CleanWorker(QThread):
    """
    Tizimni tozalash operatsiyalarini background'da bajaradi.
    Signals:
        progress: qaysi qadam bajarilayotgani haqida xabar beradi (str)
        finished_step: bitta qadam muvaffaqiyatli tugagani (bool, str)
        error_occurred: xatolik yuz berganda (str)
        finished_all: diskdagi sof o‘zgarish baytlarda (int yoki None)
    """
    progress = Signal(str)
    terminal_output = Signal(str)
    finished_step = Signal(bool, str)
    error_occurred = Signal(str)
    finished_all = Signal(object)

    def __init__(
        self,
        do_apt_cache: bool,
        do_apt_autoremove: bool,
        do_apt_leftovers: bool,
        do_flatpak: bool,
        do_journal: bool,
        parent=None,
        *,
        do_script_residue=False,
    ) -> None:
        super().__init__(parent)
        self.do_apt_cache = do_apt_cache
        self.do_apt_autoremove = do_apt_autoremove
        self.do_apt_leftovers = do_apt_leftovers
        self.do_flatpak = do_flatpak
        self.do_journal = do_journal
        self.do_script_residue = do_script_residue

    def _log(self, text: str) -> None:
        self.terminal_output.emit(text)

    @staticmethod
    def _clean_residue(_log):
        removed, failed = clean_script_residue()
        if not removed and not failed:
            return True, tr("cleaner.script_residue_empty")
        return not failed, tr("cleaner.script_residue_result", removed=removed, failed=failed)

    def run(self) -> None:
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        steps = (
            (self.do_apt_cache, "APT cache", clean_apt_cache, ("/var/cache/apt/archives",)),
            (self.do_apt_autoremove, "APT autoremove", clean_apt_autoremove,
             ("/", "/usr", "/etc", "/var/lib/dpkg", "/var/cache/apt/archives")),
            (self.do_apt_leftovers, "APT configuration", clean_apt_leftovers, ("/etc", "/var/lib/dpkg")),
            (self.do_flatpak, "Flatpak unused", clean_flatpak_unused, (data / "flatpak", "/var/lib/flatpak")),
            (self.do_journal, "Journal", clean_journal_logs, ("/var/log/journal", "/run/log/journal")),
            (self.do_script_residue, tr("cleaner.script_residue"), self._clean_residue,
             residue_locations() if self.do_script_residue else ()),
        )
        paths = {path for selected, _, _, locations in steps if selected for path in locations}
        before = None
        try:
            before = cleanup_free_space(paths)
            for selected, name, function, _ in steps:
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
            after = cleanup_free_space(paths)
            change = (sum(after[d] - before[d] for d in before)
                      if before is not None and after is not None and before.keys() == after.keys()
                      else None)
            self.finished_all.emit(change)
