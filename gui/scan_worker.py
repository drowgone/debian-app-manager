"""
QThread asosidagi worker klass.
build_app_list() va get_autostart_entries() ni background'da
chaqiradi — UI thread qotib qolmasligi uchun.
"""

from PySide6.QtCore import QThread, Signal

from core.scanner import App, build_app_list
from core.autostart import AutostartEntry, get_autostart_entries, get_systemd_boot_info


class ScanWorker(QThread):
    """
    Dasturlar va avtoishga tushish yozuvlarini background'da skanerlaydi.

    Signals:
        apps_ready: Dasturlar ro'yxati tayyor bo'lganda chiqariladi.
        autostart_ready: Avtoishga tushish ro'yxati tayyor bo'lganda chiqariladi.
        error_occurred: Xatolik yuz berganda chiqariladi.
    """
    apps_ready = Signal(list)           # list[App]
    autostart_ready = Signal(list)      # list[AutostartEntry]
    boot_info_ready = Signal(tuple)     # (str, list[tuple[str, str]])
    error_occurred = Signal(str)        # Xatolik xabari

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

    def run(self) -> None:
        """Background thread'da skanerlashni bajaradi."""
        try:
            # Dasturlar ro'yxatini yig'ish
            apps = build_app_list()
            self.apps_ready.emit(apps)
        except Exception as e:
            self.error_occurred.emit(f"Dasturlarni skanerlashda xatolik: {e}")

        try:
            # Avtoishga tushish yozuvlarini o'qish
            autostart = get_autostart_entries()
            self.autostart_ready.emit(autostart)
            
            # Systemd ma'lumotlari
            boot_info = get_systemd_boot_info()
            self.boot_info_ready.emit(boot_info)
        except Exception as e:
            self.error_occurred.emit(f"Avtoishga tushish ro'yxatini o'qishda xatolik: {e}")


class ActionWorker(QThread):
    """
    Dasturni o'chirish jarayonini background'da bajaradi.

    Signals:
        finished: O'chirish natijasi (success, message) bilan chiqariladi.
    """
    finished = Signal(bool, str)  # (success, message)

    def __init__(
        self,
        remove_func,
        identifier: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._remove_func = remove_func
        self._identifier = identifier

    def run(self) -> None:
        """Background thread'da o'chirish funksiyasini chaqiradi."""
        try:
            success, message = self._remove_func(self._identifier)
            self.finished.emit(success, message)
        except Exception as e:
            self.finished.emit(False, f"Kutilmagan xatolik: {e}")

from core.updater import check_apt_updates, check_snap_updates, check_flatpak_updates

class UpdateCheckWorker(QThread):
    """
    Background'da barcha manbalardan yangilanishlarni qidiradi.
    Signals:
        updates_ready: dict[tuple[str, str], str] ((source, identifier) -> version)
    """
    updates_ready = Signal(object)
    source_missing = Signal(str)
    check_failed = Signal(str)

    def run(self) -> None:
        updates = {}
        for source, check in (("apt", check_apt_updates), ("snap", check_snap_updates), ("flatpak", check_flatpak_updates)):
            try:
                result = check()
                if result.status == "unavailable":
                    self.source_missing.emit(source)
                elif result.status != "ok":
                    self.check_failed.emit(f"{source} ({result.status}): {result.detail}")
                else:
                    updates.update({(source, identifier): (version, result.sizes.get(identifier, "")) for identifier, version in result.updates.items()})
            except Exception as exc:
                self.check_failed.emit(f"{source}: {exc}")
        self.updates_ready.emit(updates)



class UpdateWorker(QThread):
    """
    Dasturni yangilash jarayonini real vaqtda yuklash foizlari va hajmlari bilan background'da bajaradi.
    Signals:
        finished: O'rnatish natijasi (success)
        progress_updated: real vaqt rejimida yuklash holati (masalan: "45% (12 MB / 25 MB)")
    """
    finished = Signal(bool, str)
    progress_updated = Signal(str, int)

    def __init__(
        self,
        update_func,
        identifier: str,
        source: str = "apt",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._update_func = update_func
        self._identifier = identifier
        self._source = source

    def run(self) -> None:
        # Always use the core adapter so validation and authorization are not bypassed.
        try:
            ok = self._update_func(self._identifier, self.progress_updated.emit)
            self.finished.emit(bool(ok), getattr(ok, "detail", ""))
        except Exception as exc:
            self.finished.emit(False, str(exc))


class InstallWorker(QThread):
    """Fayldan (AppImage, deb, archive) o'rnatish uchun mo'ljallangan fon ishchisi."""
    progress = Signal(str)
    terminal_output = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, file_path: str, parent=None, packages=None):
        super().__init__(parent)
        self.file_path = file_path
        self.packages = packages

    def run(self):
        from core.installer import install_file, _install_deb_files
        try:
            installer = _install_deb_files if self.packages else install_file
            success, message = installer(
                self.packages or self.file_path,
                log_callback=self.terminal_output.emit,
                progress_callback=self.progress.emit,
            )
            self.finished.emit(success, message)
        except Exception as e:
            self.finished.emit(False, f"Kutilmagan xatolik: {e}")


class PackagePlanWorker(QThread):
    """Build or recheck a package plan without blocking the UI thread."""
    result_ready = Signal(object)

    def __init__(self, source: str, action: str, identifier: str, parent=None):
        super().__init__(parent)
        self.source, self.action, self.identifier = source, action, identifier

    def run(self):
        try:
            from core.operation_plan import plan_package_operation
            plan = plan_package_operation(self.source, self.action, self.identifier)
            self.result_ready.emit((plan, ""))
        except Exception as exc:
            self.result_ready.emit((None, str(exc)))

class ArchiveReviewWorker(QThread):
    ready = Signal(object, str)

    def __init__(self, path, directory, parent):
        super().__init__(parent)
        self.path = path
        self.directory = directory

    def run(self):
        from core.installer import prepare_archive
        try:
            paths = prepare_archive(self.path, self.directory)
        except Exception as exc:
            self.ready.emit([], str(exc))
        else:
            self.ready.emit(paths, "")
