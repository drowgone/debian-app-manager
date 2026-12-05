"""
Asosiy dastur oynasi — QMainWindow + QTabWidget.

Ikkita tab:
  1) "Dasturlar" — o'rnatilgan dasturlar ro'yxati (qidiruv va filtr bilan)
  2) "Avtoishga tushish" — autorun yozuvlari (yoqish/o'chirish/olib tashlash)
"""

import os
import tempfile
from functools import partial
from shiboken6 import isValid

from datetime import datetime

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QTabWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QTableWidget, QTableWidgetItem, QLineEdit, QComboBox,
    QPushButton, QHeaderView, QMessageBox, QCheckBox,
    QStatusBar, QLabel, QAbstractItemView, QProgressBar, QSizePolicy, QMenu,
    QGridLayout, QStyle, QDialogButtonBox, QListWidgetItem, QListWidget, QTextEdit, QDialog, QFrame,
)
from PySide6.QtCore import Qt, QTimer, QSize, QSignalBlocker, QThread, QSettings
from PySide6.QtGui import QIcon, QColor, QKeySequence, QShortcut

from gui.theme import (
    apply_palette, interface_icon, colors, system_ui_font, build_stylesheet,
    terminal_stylesheet, info_banner_stylesheet,
    TAB_ICONS, ACTION_ICONS,
)
from gui.i18n import LANGUAGES, current_language, set_language, tr

from core.scanner import App
from core.launcher import launch_app
from core.updater import update_apt_package, update_snap_package, update_flatpak_app
from core.autostart import (
    AutostartEntry, toggle_autostart, remove_autostart_entry,
)
from core.remover import (
    remove_apt_package, remove_snap_package,
    remove_flatpak_app, remove_manual_app, get_manual_app_binary,
)
from core.installer import ARCHIVE_SUFFIXES
from gui.scan_worker import ArchiveReviewWorker, ScanWorker, ActionWorker, UpdateCheckWorker, UpdateWorker, InstallWorker, PackagePlanWorker
from gui.clean_worker import CleanWorker
from gui.widgets import (
    SourceBadge, RemoveButton, AutostartRemoveButton, UpdateBadge, UpdateButton,
    AppInfoWidget,
)
from gui.animations import (
    OperationOverlay, AnimatedProgressBar, OperationBadge,
    SuccessFlash, RotatingIconButton, TextSpinnerLabel, PulseAnimator,
    OverlayContainer,
)
from gui.scripts_tab import ScriptsTab
from gui.disk_map import DiskMap, format_bytes
from gui.update_meter import UpdateMeter
from gui.app_detail_dialog import AppDetailDialog
from gui.layout_helpers import CardFrame, CountBadge, InfoBanner, SectionHeader, TabToolbar


class MainWindow(QMainWindow):
    """Dasturning asosiy oynasi."""

    _TAB_APPS = 0
    _TAB_SCRIPTS = 1
    _TAB_AUTOSTART = 2
    _TAB_CLEANER = 3
    _TAB_ERRORS = 4

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(tr("app.title"))
        self.setMinimumSize(720, 540)
        self.resize(1100, 720)
        self.setWindowIcon(
            QIcon.fromTheme("system-software-install", QIcon.fromTheme("applications-system"))
        )
        # Drag and drop ni yoqish
        self.setAcceptDrops(True)

        # Ma'lumotlar
        self._apps: list[App] = []
        self._autostart_entries: list[AutostartEntry] = []
        self._errors: list[str] = []
        self._scan_worker: ScanWorker | None = None
        self._update_check_worker: UpdateCheckWorker | None = None
        self._update_worker: UpdateWorker | None = None
        self._update_queue = []
        self._queue_results = None
        self._updating_apps: set[tuple[str, str]] = set()  # app identifiers currently updating
        self._removing_apps: set[tuple[str, str]] = set()  # app identifiers currently removing
        self._remove_worker: ActionWorker | None = None
        self._clean_worker: CleanWorker | None = None
        self._install_worker: InstallWorker | None = None
        self._install_dialog: QDialog | None = None
        self._last_boot_info: tuple[str, list[tuple[str, str]]] | None = None

        self._clean_results: list[tuple[bool, str]] = []
        self._clean_complete = False
        self._clean_change = None
        self._update_check_failed = False
        self._planning = False
        self._plan_worker = None
        self._archive_stage = None
        self._close_pending = False
        self._scan_pending = False
        self._inventory_refresh_busy = False
        self._refresh_indicator_active = False
        self._missing_sources = set()
        self._inventory_ready = False

        # UI
        apply_palette()
        self._setup_ui()
        self._refresh_icons()
        self.setStyleSheet(build_stylesheet())
        self.setFont(system_ui_font(10))
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)
        QShortcut(QKeySequence("F5"), self, activated=self._refresh_current_tab)

        # Animatsiya yordamchilari
        self._refresh_animator = RotatingIconButton(
            self._refresh_btn, tr("refresh"), tr("refresh.busy")
        )
        self._tabs.currentChanged.connect(self._sync_refresh_button)
        self._scripts.refresh_state_changed.connect(self._sync_refresh_button)
        self._disk_tools = None
        self._disk_timer = QTimer(self)
        self._disk_timer.setSingleShot(True)
        self._disk_timer.setInterval(200)
        self._disk_timer.timeout.connect(self._refresh_disk)
        self._scripts.inventory_scanned.connect(self._on_disk_scripts_ready)
        self._sync_refresh_button()
        self._status_pulse: PulseAnimator | None = None

        geometry = QSettings("Donegrow", "DebianAppManager").value("windowGeometry")
        if geometry:
            self.restoreGeometry(geometry)

        # Boshlang'ich skanerlash
        QTimer.singleShot(100, self._start_scan)

    def closeEvent(self, event):
        self._scripts.cancel_registry_check()
        if self._planning or any(worker.isRunning() for worker in self.findChildren(QThread)):
            event.ignore()
            if not self._close_pending:
                self._close_pending = True
                self._status_bar.showMessage(tr("window.finishing"))
                QTimer.singleShot(150, self._retry_close)
            return
        QSettings("Donegrow", "DebianAppManager").setValue("windowGeometry", self.saveGeometry())
        super().closeEvent(event)

    def _retry_close(self):
        self._close_pending = False
        self.close()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_navigation"):
            wide = self.width() >= 1000
            self._navigation.setVisible(wide)
            self._tabs.tabBar().setVisible(not wide)

    def _set_tab_title(self, index, title):
        self._tabs.setTabText(index, title)
        self._navigation.item(index).setText(title)

    def _focus_search(self) -> None:
        self._tabs.setCurrentIndex(self._TAB_APPS)
        self._search_input.setFocus()
        self._search_input.selectAll()

    def _operation_busy(self, *, queue_step=False) -> bool:
        workers = (self._install_worker, self._update_worker, self._remove_worker, self._clean_worker)
        if (self._close_pending or self._planning or self._scripts.mutating
                or (self._queue_results is not None and not queue_step)
                or any(worker is not None and worker.isRunning() for worker in workers)):
            QMessageBox.information(self, tr("operation.busy_title"), tr("operation.busy"))
            return True
        return False

    def _confirm_action(self, title: str, details: str, action: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(details)
        proceed = box.addButton(action, QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(tr("operation.cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() == proceed

    def _review_package_action(self, app: App, action: str, details: str, title: str, button: str, execute, *, on_skip=None) -> None:
        """Review a fresh plan and refuse execution if its fingerprint changes."""
        if self._operation_busy(queue_step=on_skip is not None):
            if on_skip:
                on_skip(tr("operation.busy"))
            return
        self._planning = True
        self._status_bar.showMessage(tr("plan.building"))

        def fail(message: str) -> None:
            self._planning = False
            self._status_bar.showMessage(message, 10000)
            if on_skip:
                on_skip(message)
            else:
                QMessageBox.warning(self, tr("error.title"), message)

        def after_check(result) -> None:
            plan, error = result
            if error or plan is None or plan.error:
                fail(tr("plan.failed", error=error or getattr(plan, "error", "")) + ("\n" + plan.summary if on_skip and plan and plan.summary else ""))
                return
            if (plan.source, plan.action, plan.identifier) != (app.source, action, app.identifier):
                fail(tr("plan.changed"))
                return
            message = details + tr("plan.summary", summary=plan.summary)
            if not plan.known:
                message += "\n\n" + tr("plan.unknown")
            if self._close_pending or not self._confirm_action(title, message, button):
                self._planning = False
                self._status_bar.showMessage(tr("ready"), 5000)
                if on_skip:
                    on_skip("")
                return
            original_fingerprint = plan.fingerprint
            def after_recheck(result) -> None:
                new_plan, new_error = result
                if (new_error or new_plan is None or new_plan.error or
                    (new_plan.source, new_plan.action, new_plan.identifier) != (app.source, action, app.identifier) or
                    new_plan.fingerprint != original_fingerprint):
                    fail(tr("plan.changed"))
                    return
                self._planning = False
                if not self._close_pending:
                    execute()
            self._plan_worker = PackagePlanWorker(app.source, action, app.identifier, self)
            self._plan_worker.result_ready.connect(after_recheck)
            self._plan_worker.start()

        self._plan_worker = PackagePlanWorker(app.source, action, app.identifier, self)
        self._plan_worker.result_ready.connect(after_check)
        self._plan_worker.start()

    # ── UI qurish ──────────────────────────────────────────────────────────

    def _setup_ui(self) -> None:
        """Asosiy UI komponentlarini yaratadi."""
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # GNOME-style header bar
        header = self._create_header()
        layout.addWidget(header)

        # Tab widget
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(10, 5, 10, 5)
        content_layout.setSpacing(0)

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        content_layout.addWidget(self._tabs)
        body = QHBoxLayout()
        body.setSpacing(0)
        self._navigation = QListWidget()
        self._navigation.setObjectName("navigation")
        self._navigation.setFixedWidth(196)
        self._navigation.setAccessibleName(tr("navigation"))
        body.addWidget(self._navigation)
        body.addWidget(content, stretch=1)
        layout.addLayout(body, stretch=1)

        # Tab 1: Dasturlar
        apps_tab = self._create_apps_tab()
        self._tabs.addTab(
            apps_tab,
            QIcon.fromTheme(TAB_ICONS["apps"]),
            tr("tabs.apps"),
        )

        # Tab 2: Skriptlar
        self._scripts = ScriptsTab(self)
        self._tabs.addTab(self._scripts, QIcon.fromTheme(TAB_ICONS["scripts"]), tr("scripts.title"))

        # Tab 3: Avtoishga tushish
        autostart_tab = self._create_autostart_tab()
        self._tabs.addTab(
            autostart_tab,
            QIcon.fromTheme(TAB_ICONS["autostart"]),
            tr("tabs.autostart"),
        )

        # Tab 4: Tozalash
        cleaner_tab = self._create_cleaner_tab()
        self._tabs.addTab(
            cleaner_tab,
            QIcon.fromTheme(TAB_ICONS["cleaner"]),
            tr("tabs.cleaner"),
        )

        # Tab 5: Xatoliklar
        errors_tab = self._create_errors_tab()
        self._tabs.addTab(
            errors_tab,
            QIcon.fromTheme(TAB_ICONS["errors"]),
            tr("tabs.errors"),
        )

        for index in range(self._tabs.count()):
            item = QListWidgetItem(self._tabs.tabIcon(index), self._tabs.tabText(index))
            item.setSizeHint(QSize(160, 42))
            self._navigation.addItem(item)
        self._navigation.setCurrentRow(0)
        self._navigation.currentRowChanged.connect(self._tabs.setCurrentIndex)
        self._tabs.currentChanged.connect(self._navigation.setCurrentRow)

        # Status bar
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._status_bar.showMessage(tr("ready"))

    def _create_header(self) -> QFrame:
        """GNOME-style header bar — sarlavha va yangilash tugmasi."""
        header = QFrame()
        header.setObjectName("headerBar")
        header.setFixedHeight(46)

        layout = QHBoxLayout(header)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(5)

        # Ilova ikonkasi
        app_icon = QLabel()
        icon = QIcon.fromTheme(
            "system-software-install",
            QIcon.fromTheme("applications-system"),
        )
        app_icon.setPixmap(icon.pixmap(QSize(32, 32)))
        app_icon.setFixedSize(32, 32)
        layout.addWidget(app_icon)

        # Sarlavha ustuni
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        title_col.setContentsMargins(0, 0, 0, 0)

        self._title_label = QLabel(tr("app.title"))
        self._title_label.setObjectName("appTitle")
        self._title_label.setFont(system_ui_font(15, bold=True))
        title_col.addWidget(self._title_label)

        self._subtitle_label = QLabel(tr("app.subtitle"))
        self._subtitle_label.setObjectName("appSubtitle")
        self._subtitle_label.setFont(system_ui_font(10))
        title_col.addWidget(self._subtitle_label)

        layout.addLayout(title_col)
        self._disk_map = DiskMap(header)
        layout.addWidget(self._disk_map, stretch=1)

        self._language_label = QLabel(tr("language.label"))
        self._language_label.setObjectName("appSubtitle")
        layout.addWidget(self._language_label)

        self._language_combo = QComboBox()
        self._language_combo.setMinimumWidth(115)
        for code, label in LANGUAGES.items():
            self._language_combo.addItem(label, code)
        active_index = self._language_combo.findData(current_language())
        if active_index >= 0:
            self._language_combo.setCurrentIndex(active_index)
        self._language_combo.currentIndexChanged.connect(self._on_language_changed)
        layout.addWidget(self._language_combo)

        # Mavzu Toggle tugmasi (Quyosh / Oy)
        from gui.theme import get_theme_mode, set_theme_mode, is_dark_mode
        self._theme_toggle_btn = QPushButton()
        self._theme_toggle_btn.setFixedSize(36, 36)
        self._theme_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_toggle_btn.clicked.connect(self._toggle_theme_mode)
        self._update_theme_toggle_icon()
        layout.addWidget(self._theme_toggle_btn)

        self._refresh_btn = QPushButton(f"  {tr('refresh')}")
        self._refresh_btn.setObjectName("refreshBtn")
        self._refresh_btn.setIcon(QIcon.fromTheme(ACTION_ICONS["refresh"]))
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.clicked.connect(self._refresh_current_tab)
        layout.addWidget(self._refresh_btn)

        return header

    def _refresh_icons(self):
        sp = QStyle.StandardPixmap
        for index,key,fallback in (
            (self._TAB_APPS,"apps",sp.SP_FileDialogListView),
            (self._TAB_SCRIPTS,"scripts",sp.SP_FileIcon),
            (self._TAB_AUTOSTART,"autostart",sp.SP_MediaPlay),
            (self._TAB_CLEANER,"cleaner",sp.SP_TrashIcon),
            (self._TAB_ERRORS,"errors",sp.SP_MessageBoxWarning),
        ):
            icon = interface_icon(TAB_ICONS[key], fallback)
            self._tabs.setTabIcon(index, icon)
            self._navigation.item(index).setIcon(icon)
        for button, name, fallback in (
            (self._refresh_btn, ACTION_ICONS["refresh"], sp.SP_BrowserReload),
            (self._install_file_btn, ACTION_ICONS["install"], sp.SP_DialogOpenButton),
            (self._start_clean_btn, ACTION_ICONS["remove"], sp.SP_TrashIcon),
        ):
            button.setIcon(interface_icon(name, fallback, foreground="#ffffff"))
        self._clear_errors_btn.setIcon(interface_icon("edit-clear", sp.SP_DialogResetButton))
        self._search_action.setIcon(interface_icon(ACTION_ICONS["search"], sp.SP_FileDialogContentsView))

    def _update_theme_toggle_icon(self) -> None:
        """Mavzu rejimiga qarab Quyosh/Oy ikonkasini va tooltipni yangilaydi."""
        from gui.theme import is_dark_mode
        if is_dark_mode():
            # Qorong'u bo'lsa Quyosh ikonka (yorug'ga o'tish uchun)
            icon = interface_icon("weather-clear-symbolic")
            self._theme_toggle_btn.setIcon(icon)
            self._theme_toggle_btn.setToolTip(tr("theme.to_light"))
            self._theme_toggle_btn.setAccessibleName(tr("theme.to_light"))
        else:
            # Yorug' bo'lsa Oy ikonka (qorong'uga o'tish uchun)
            icon = interface_icon("weather-clear-night-symbolic")
            self._theme_toggle_btn.setIcon(icon)
            self._theme_toggle_btn.setToolTip(tr("theme.to_dark"))
            self._theme_toggle_btn.setAccessibleName(tr("theme.to_dark"))

    def _toggle_theme_mode(self) -> None:
        """Mavzuni foydalanuvchi tanlaganiga qarab almashtiradi."""
        from gui.theme import is_dark_mode, set_theme_mode
        current_dark = is_dark_mode()
        if current_dark:
            set_theme_mode("light")
        else:
            set_theme_mode("dark")

        apply_palette()
        self._refresh_icons()
        self._clean_terminal.setStyleSheet(terminal_stylesheet())
        # Oyna va barcha widgetlar uslubini (stylesheet) yangilash
        self.setStyleSheet(build_stylesheet())
        self._update_theme_toggle_icon()
        self._apply_language()  # jadval va widget ranglarini qayta bo'yash

    def _on_language_changed(self, index: int) -> None:
        """Language selector changed — update the UI and persist the choice."""
        language = self._language_combo.itemData(index)
        if not language:
            return
        set_language(str(language))
        self._apply_language()

    def _apply_language(self) -> None:
        """Refresh visible UI text after the current language changes."""
        self.setWindowTitle(tr("app.title"))

        self._update_theme_toggle_icon()
        self._boot_toggle.setText(tr("boot.details"))
        self._update_meter.refresh()
        self._disk_map.translate()
        if hasattr(self, "_title_label"):
            self._title_label.setText(tr("app.title"))
        if hasattr(self, "_subtitle_label"):
            self._subtitle_label.setText(tr("app.subtitle"))
        if hasattr(self, "_language_label"):
            self._language_label.setText(tr("language.label"))
        if hasattr(self, "_refresh_btn"):
            self._refresh_animator.set_labels(tr("refresh"), tr("refresh.busy"))
            self._sync_refresh_button()

        if hasattr(self, "_apps_header"):
            self._apps_header.set_text(tr("apps.header"), tr("apps.subtitle"))
            self._updates_only.setText(tr("apps.updates_only"))
            self._queue_update_btn.setText(tr("queue.title"))
        if hasattr(self, "_autostart_header"):
            self._autostart_header.set_text(tr("autostart.header"), tr("autostart.subtitle"))
        if hasattr(self, "_errors_header"):
            self._errors_header.set_text(tr("errors.header"), tr("errors.subtitle"))

        if hasattr(self, "_apps_table"):
            self._apps_table.setHorizontalHeaderLabels([
                tr("apps.col.name"), tr("apps.col.source"), tr("apps.col.action")
            ])
        if hasattr(self, "_autostart_table"):
            self._autostart_table.setHorizontalHeaderLabels([
                tr("autostart.col.name"), tr("autostart.col.status"), tr("autostart.col.action")
            ])

        if hasattr(self, "_tabs"):
            count = sum(app.has_update for app in self._apps)
            self._set_tab_title(self._TAB_APPS, tr("tabs.apps") + (f" ({count})" if count else ""))
            self._set_tab_title(self._TAB_AUTOSTART, tr("tabs.autostart"))
            self._set_tab_title(self._TAB_CLEANER, tr("tabs.cleaner"))
            self._set_tab_title(self._TAB_ERRORS, self._errors_tab_title())
            self._set_tab_title(self._tabs.indexOf(self._scripts), tr("scripts.title"))
            self._scripts.translate()

        if hasattr(self, "_status_bar"):
            self._status_bar.showMessage(tr("ready"))

        if hasattr(self, "_search_input"):
            self._search_input.setPlaceholderText(tr("apps.search"))
            self._search_input.setAccessibleName(tr("apps.search"))
            self._navigation.setAccessibleName(tr("navigation"))
            self._cleaner_options_title.setText(tr("cleaner.options"))

        if hasattr(self, "_source_filter"):
            current_source = self._source_filter.currentData()
            self._source_filter.blockSignals(True)
            self._source_filter.clear()
            self._source_filter.addItem(tr("apps.all"), None)
            self._source_filter.addItem("APT", "apt")
            self._source_filter.addItem("Snap", "snap")
            self._source_filter.addItem("Flatpak", "flatpak")
            self._source_filter.addItem("AppImage", "appimage")
            self._source_filter.addItem(tr("apps.manual"), "manual")
            if current_source is not None:
                index = self._source_filter.findData(current_source)
                if index >= 0:
                    self._source_filter.setCurrentIndex(index)
                else:
                    self._source_filter.setCurrentIndex(0)
            else:
                self._source_filter.setCurrentIndex(0)
            self._source_filter.blockSignals(False)

        if hasattr(self, "_install_file_btn"):
            self._install_file_btn.setText(f"  {tr('apps.install_file')}")
        if hasattr(self, "_clear_errors_btn"):
            self._copy_errors_btn.setText(tr("errors.copy"))
            self._copy_errors_btn.setToolTip(tr("errors.copy_hint"))
            self._copy_all_errors_btn.setText(tr("errors.copy_all"))
            self._clear_errors_btn.setText(f"  {tr('errors.clear')}")
        if hasattr(self, "_chk_apt_cache"):
            self._chk_apt_cache.setText(tr("cleaner.apt_cache"))
        if hasattr(self, "_chk_apt_autoremove"):
            self._chk_apt_autoremove.setText(tr("cleaner.autoremove"))
        if hasattr(self, "_chk_apt_leftovers"):
            self._chk_apt_leftovers.setText(tr("cleaner.leftovers"))
        if hasattr(self, "_chk_flatpak"):
            self._chk_flatpak.setText(tr("cleaner.flatpak"))
        if hasattr(self, "_chk_journal"):
            self._chk_journal.setText(tr("cleaner.journal"))
            self._chk_script_residue.setText(tr("cleaner.script_residue"))
            self._chk_script_residue.setToolTip(tr("cleaner.script_residue_scope"))
        if hasattr(self, "_start_clean_btn"):
            self._start_clean_btn.setText(f"  {tr('cleaner.start')}")
        if hasattr(self, "_cleaner_header"):
            self._cleaner_header.set_text(tr("cleaner.header"), tr("cleaner.subtitle"), tr("cleaner.info"))
        if self._clean_complete:
            self._clean_summary.setText(self._clean_space_text())
            self._clean_summary.setToolTip(tr("cleaner.space_note"))
            self._autostart_header.set_text(tr("autostart.header"), tr("autostart.subtitle"), tr("autostart.info"))
        if hasattr(self, "_app_count_label"):
            self._populate_apps_table()
        if hasattr(self, "_autostart_table") and self._autostart_entries:
            self._populate_autostart_table()
        if hasattr(self, "_boot_info_label") and self._last_boot_info is not None:
            self._on_boot_info_ready(self._last_boot_info)
        self._refresh_errors_tab_title()

    def _errors_tab_title(self) -> str:
        if self._errors:
            return f"{tr('tabs.errors')} ({len(self._errors)})"
        return tr("tabs.errors")

    def _refresh_errors_tab_title(self) -> None:
        if hasattr(self, "_tabs"):
            self._set_tab_title(self._TAB_ERRORS, self._errors_tab_title())

    def _create_apps_tab(self) -> QWidget:
        """Dasturlar tab'ini yaratadi."""
        c = colors()
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 3, 0, 0)
        layout.setSpacing(5)

        self._apps_header = SectionHeader(
            tr("apps.header"),
            tr("apps.subtitle"),
            "application-x-executable-symbolic",
        )
        heading = QHBoxLayout()
        heading.addWidget(self._apps_header, stretch=1)
        self._updates_only = QCheckBox(tr("apps.updates_only"))
        self._updates_only.toggled.connect(self._filter_apps)
        heading.addWidget(self._updates_only)
        self._queue_update_btn = QPushButton(tr("queue.title"))
        self._queue_update_btn.setEnabled(False)
        self._queue_update_btn.clicked.connect(self._choose_update_queue)
        heading.addWidget(self._queue_update_btn)
        layout.addLayout(heading)

        # Qidiruv va filtr satri
        toolbar = TabToolbar()

        self._search_input = QLineEdit()
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setPlaceholderText(tr("apps.search"))
        self._search_action = self._search_input.addAction(
            QIcon.fromTheme(ACTION_ICONS["search"]), QLineEdit.ActionPosition.LeadingPosition
        )
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._filter_apps)
        self._search_input.textChanged.connect(lambda: self._search_timer.start())
        self._search_input.setAccessibleName(tr("apps.search"))
        toolbar.add_widget(self._search_input, stretch=1)

        self._source_filter = QComboBox()
        self._source_filter.addItem(tr("apps.all"), None)
        self._source_filter.addItem("APT", "apt")
        self._source_filter.addItem("Snap", "snap")
        self._source_filter.addItem("Flatpak", "flatpak")
        self._source_filter.addItem("AppImage", "appimage")
        self._source_filter.addItem(tr("apps.manual"), "manual")
        self._source_filter.setCurrentIndex(0)
        self._source_filter.currentIndexChanged.connect(self._filter_apps)
        toolbar.add_widget(self._source_filter)

        self._app_count_label = CountBadge("")
        toolbar.add_widget(self._app_count_label)

        self._install_file_btn = QPushButton(f"  {tr('apps.install_file')}")
        self._install_file_btn.setObjectName("primaryBtn")
        self._install_file_btn.setIcon(QIcon.fromTheme(ACTION_ICONS["install"]))
        self._install_file_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._install_file_btn.clicked.connect(self._on_install_file)
        toolbar.add_widget(self._install_file_btn)

        layout.addWidget(toolbar)

        # Jadval
        self._apps_table = QTableWidget()
        self._apps_table.setColumnCount(3)
        self._apps_table.setHorizontalHeaderLabels([
            tr("apps.col.name"), tr("apps.col.source"), tr("apps.col.action")
        ])
        self._apps_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self._apps_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Fixed
        )
        self._apps_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Fixed
        )
        self._apps_table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._apps_table.setColumnWidth(1, 145)
        self._apps_table.setColumnWidth(2, 130)
        self._apps_table.verticalHeader().setVisible(False)
        self._apps_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._apps_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._apps_table.setAlternatingRowColors(True)
        self._apps_table.setIconSize(QSize(32, 32))
        self._apps_table.setShowGrid(False)
        self._apps_table.cellClicked.connect(self._on_app_cell_clicked)
        self._apps_table.cellActivated.connect(self._on_app_cell_clicked)

        # Jadval + skanerlash overlay konteyneri
        self._scan_overlay = OperationOverlay()
        self._success_flash = SuccessFlash()
        self._table_container = OverlayContainer(
            self._apps_table, self._scan_overlay, self._success_flash
        )

        table_card = CardFrame()
        table_card._layout.setContentsMargins(1, 1, 1, 1)
        self._empty_apps = QLabel()
        self._empty_apps.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_apps.setWordWrap(True)
        self._empty_apps.hide()
        table_card.add_widget(self._empty_apps, stretch=1)
        table_card.add_widget(self._table_container, stretch=1)
        layout.addWidget(table_card, stretch=1)
        self._update_meter = UpdateMeter()
        layout.addWidget(self._update_meter)
        return widget

    def _create_autostart_tab(self) -> QWidget:
        """Avtoishga tushish tab'ini yaratadi."""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 3, 0, 0)
        layout.setSpacing(5)

        self._autostart_header = SectionHeader(
            tr("autostart.header"),
            tr("autostart.subtitle"),
            "system-run-symbolic",
            tr("autostart.info"),
        )
        layout.addWidget(self._autostart_header)

        self._boot_info_label = QLabel(
            tr("boot.not_found")
        )
        self._boot_toggle = QPushButton(tr("boot.details"))
        self._boot_toggle.setCheckable(True)
        self._boot_toggle.toggled.connect(self._boot_info_label.setVisible)
        self._boot_info_label.hide()
        layout.addWidget(self._boot_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        self._boot_info_label.setWordWrap(True)
        self._boot_info_label.setStyleSheet("padding: 8px 12px; background-color: transparent;")
        layout.addWidget(self._boot_info_label)

        # Jadval
        self._autostart_table = QTableWidget()
        self._autostart_table.setColumnCount(3)
        self._autostart_table.setHorizontalHeaderLabels([
            tr("autostart.col.name"), tr("autostart.col.status"), tr("autostart.col.action")
        ])
        self._autostart_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self._autostart_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Fixed
        )
        self._autostart_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Fixed
        )
        self._autostart_table.setColumnWidth(1, 130)
        self._autostart_table.setColumnWidth(2, 130)
        self._autostart_table.verticalHeader().setVisible(False)
        self._autostart_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._autostart_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._autostart_table.setAlternatingRowColors(True)
        self._autostart_table.setIconSize(QSize(32, 32))
        self._autostart_table.setShowGrid(False)

        self._autostart_card = CardFrame()
        self._autostart_card._layout.setContentsMargins(1, 1, 1, 1)
        self._autostart_card.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._autostart_card.add_widget(self._autostart_table)
        layout.addWidget(self._autostart_card, stretch=1)
        return widget

    def _create_cleaner_tab(self) -> QWidget:
        """Tozalash tab'ini yaratadi (Katta banner Hover Info ga o'zgartirildi)."""
        c = colors()
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 3, 0, 0)
        layout.setSpacing(5)

        self._cleaner_header = SectionHeader(
            tr("cleaner.header"),
            tr("cleaner.subtitle"),
            "edit-clear-all-symbolic",
            tr("cleaner.info"),
        )
        layout.addWidget(self._cleaner_header)

        options_card = CardFrame()
        options_layout = options_card._layout
        options_layout.setContentsMargins(10, 5, 10, 5)
        options_layout.setSpacing(2)
        self._cleaner_options_title = QLabel(tr("cleaner.options"))
        self._cleaner_options_title.setObjectName("sectionTitle")
        options_layout.addWidget(self._cleaner_options_title)
        choices = QGridLayout()
        choices.setVerticalSpacing(1)
        options_layout.addLayout(choices)

        self._chk_apt_cache = QCheckBox(tr("cleaner.apt_cache"))
        self._chk_apt_cache.setChecked(False)
        choices.addWidget(self._chk_apt_cache, 0, 0)

        self._chk_apt_autoremove = QCheckBox(tr("cleaner.autoremove"))
        self._chk_apt_autoremove.setChecked(False)
        choices.addWidget(self._chk_apt_autoremove, 0, 1)

        self._chk_apt_leftovers = QCheckBox(tr("cleaner.leftovers"))
        self._chk_apt_leftovers.setChecked(False)
        choices.addWidget(self._chk_apt_leftovers, 1, 0)

        self._chk_flatpak = QCheckBox(tr("cleaner.flatpak"))
        self._chk_flatpak.setChecked(False)
        choices.addWidget(self._chk_flatpak, 1, 1)

        self._chk_journal = QCheckBox(tr("cleaner.journal"))
        self._chk_journal.setChecked(False)
        choices.addWidget(self._chk_journal, 2, 0)

        self._chk_script_residue = QCheckBox(tr("cleaner.script_residue"))
        self._chk_script_residue.setToolTip(tr("cleaner.script_residue_scope"))
        choices.addWidget(self._chk_script_residue, 2, 1)

        layout.addWidget(options_card)

        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)

        self._start_clean_btn = QPushButton(f"  {tr('cleaner.start')}")
        self._start_clean_btn.setObjectName("dangerBtn")
        self._start_clean_btn.setIcon(QIcon.fromTheme(ACTION_ICONS["remove"]))
        self._start_clean_btn.setMinimumHeight(40)
        self._start_clean_btn.setMinimumWidth(200)
        self._start_clean_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._start_clean_btn.clicked.connect(self._start_cleaning)
        btn_layout.addWidget(self._start_clean_btn)
        self._clean_summary = QLabel()
        self._clean_summary.setTextFormat(Qt.TextFormat.PlainText)
        self._clean_summary.setWordWrap(True)
        self._clean_summary.hide()
        btn_layout.addWidget(self._clean_summary, stretch=1)

        layout.addLayout(btn_layout)

        self._clean_terminal = QTextEdit()
        self._clean_terminal.document().setMaximumBlockCount(1000)
        self._clean_terminal.setObjectName("terminal")
        self._clean_terminal.setReadOnly(True)
        self._clean_terminal.setStyleSheet(terminal_stylesheet())
        self._clean_terminal.setMinimumHeight(90)
        terminal_card = CardFrame()
        terminal_card._layout.setContentsMargins(1, 1, 1, 1)
        terminal_card.add_widget(self._clean_terminal, stretch=1)
        layout.addWidget(terminal_card, stretch=1)

        return widget

    def _create_errors_tab(self) -> QWidget:
        """Xatoliklar tab'ini yaratadi."""
        c = colors()
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 3, 0, 0)
        layout.setSpacing(5)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        self._errors_header = SectionHeader(
            tr("errors.header"),
            tr("errors.subtitle"),
            "dialog-warning-symbolic",
        )
        header_layout.addWidget(self._errors_header)
        header_layout.addStretch()

        self._copy_errors_btn = QPushButton(tr("errors.copy"))
        self._copy_errors_btn.setToolTip(tr("errors.copy_hint"))
        self._copy_errors_btn.setEnabled(False)
        self._copy_errors_btn.clicked.connect(self._copy_errors)
        header_layout.addWidget(self._copy_errors_btn)

        self._copy_all_errors_btn = QPushButton(tr("errors.copy_all"))
        self._copy_all_errors_btn.setEnabled(False)
        self._copy_all_errors_btn.clicked.connect(lambda: self._copy_errors(copy_all=True))
        header_layout.addWidget(self._copy_all_errors_btn)

        self._clear_errors_btn = QPushButton(f"  {tr('errors.clear')}")
        self._clear_errors_btn.setIcon(QIcon.fromTheme("edit-clear"))
        self._clear_errors_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_errors_btn.clicked.connect(self._clear_errors)
        header_layout.addWidget(self._clear_errors_btn)

        layout.addLayout(header_layout)

        self._errors_list = QListWidget()
        self._errors_list.setObjectName("errorList")
        self._errors_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        shortcut = QShortcut(QKeySequence.StandardKey.Copy, self._errors_list)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self._copy_errors)
        self._errors_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._errors_list.customContextMenuRequested.connect(self._show_errors_menu)
        list_card = CardFrame()
        list_card._layout.setContentsMargins(1, 1, 1, 1)
        list_card.add_widget(self._errors_list, stretch=1)
        layout.addWidget(list_card, stretch=1)

        return widget

    # ── Skanerlash ─────────────────────────────────────────────────────────

    def _refresh_current_tab(self, *_):
        if self._close_pending:
            return
        if self._tabs.currentWidget() is self._scripts:
            if self._scripts.can_reload():
                self._scripts.reload()
        else:
            self._start_scan()

    def _sync_refresh_button(self, *_):
        scripts_active = self._tabs.currentWidget() is self._scripts
        self._refresh_btn.setToolTip(tr("scripts.refresh_hint" if scripts_active else "refresh"))
        busy = (not self._scripts.can_reload()) if scripts_active else self._inventory_refresh_busy
        if busy!=self._refresh_indicator_active:
            self._refresh_indicator_active=busy
            if busy:
                self._refresh_animator.start()
            else:
                self._refresh_animator.stop()

    def _start_scan(self) -> None:
        """Background'da skanerlashni boshlaydi."""
        if self._close_pending:
            return
        if any(w and w.isRunning() for w in (self._scan_worker, self._update_check_worker)):
            self._scan_pending = True
            return

        self._scan_pending = False
        self._inventory_refresh_busy = True
        self._sync_refresh_button()
        self._scan_overlay.show_operation(
            tr("scan.operation"),
            tr("scan.sub"),
        )
        self._status_bar.showMessage(tr("scan.status"))
        self._pulse_status_bar(True)

        self._scan_worker = ScanWorker(self)
        self._scan_worker.apps_ready.connect(self._on_apps_ready)
        self._scan_worker.autostart_ready.connect(self._on_autostart_ready)
        self._scan_worker.boot_info_ready.connect(self._on_boot_info_ready)
        self._scan_worker.error_occurred.connect(self._on_scan_error)
        self._scan_worker.finished.connect(self._on_scan_finished)
        self._scan_worker.start()

    def _on_apps_ready(self, apps: list[App]) -> None:
        """Dasturlar ro'yxati tayyor bo'lganda chaqiriladi."""
        self._inventory_ready = True
        self._apps = apps
        self._disk_tools = None
        self._disk_timer.start()
        self._scripts.invalidate(apps)
        self._populate_apps_table()

    def _on_disk_scripts_ready(self):
        self._disk_tools = tuple(self._scripts.tools.values())
        self._disk_timer.start()

    def _refresh_disk(self):
        if not self._close_pending and self.isVisible():
            self._disk_map.refresh(self._apps, self._scripts.projects, tools=self._disk_tools)

    def _on_autostart_ready(self, entries: list) -> None:
        """Avtoishga tushish ro'yxati tayyor bo'lganda chaqiriladi."""
        self._autostart_entries = entries
        self._populate_autostart_table()
        
    def _on_boot_info_ready(self, boot_info: tuple[str, list[tuple[str, str]]]) -> None:
        """Tizim yuklanish vaqti tayyor bo'lganda chaqiriladi."""
        self._last_boot_info = boot_info
        overall, top = boot_info
        
        lines = [
            tr("boot.time", overall=overall or tr("not_detected")),
            tr("boot.top"),
        ]
        if top:
            for srv, time_str in top:
                lines.append(f" • {srv} — {time_str}")
        else:
            lines.append(tr("boot.not_found"))

        self._boot_info_label.setTextFormat(Qt.TextFormat.PlainText)
        self._boot_info_label.setText("\n".join(lines))

    def _on_scan_error(self, message: str) -> None:
        """Skanerlashda xatolik bo'lganda chaqiriladi."""
        self._status_bar.showMessage(f"⚠️  {message}", 5000)
        self._add_error(tr("scan.error", message=message))

    def _start_update_check(self) -> None:
        self._update_check_failed = False
        self._update_check_worker = UpdateCheckWorker(self)
        self._missing_sources.clear()
        self._update_check_worker.source_missing.connect(self._source_missing)
        self._update_check_worker.check_failed.connect(self._on_update_check_failed)
        self._update_check_worker.updates_ready.connect(self._on_updates_ready)
        self._update_check_worker.finished.connect(self._check_scan_pending)
        self._update_check_worker.start()

    def _check_scan_pending(self):
        self._inventory_refresh_busy = False
        self._sync_refresh_button()
        if self._scan_pending:
            self._start_scan()

    def _source_missing(self, source):
        self._missing_sources.add(source)
        if any(app.source == source for app in self._apps):
            self._on_update_check_failed(tr("source.unavailable", source=source))

    def _on_update_check_failed(self, message: str) -> None:
        self._update_check_failed = True
        self._add_error(tr("updates.failed_check", message=message))

    def _on_updates_ready(self, updates: dict) -> None:
        count = 0
        for app in self._apps:
            key = (app.source, app.identifier)
            app.has_update = key in updates
            info = updates.get(key, "")
            app.new_version, app.update_size = info if isinstance(info, tuple) else (info, "")
            if app.has_update:
                count += 1
        self._pulse_status_bar(False)
        self._populate_apps_table()

        self._queue_update_btn.setEnabled(self._queue_results is None and bool(self._queue_candidates()))
        # Tab sarlavhasiga yangilanishlar sonini qo'shish
        if count > 0:
            self._set_tab_title(self._TAB_APPS, f"{tr('tabs.apps')} ({count})")
        else:
            self._set_tab_title(self._TAB_APPS, tr("tabs.apps"))

        if self._close_pending:
            return
        if self._update_check_failed:
            self._status_bar.showMessage(tr("updates.failed_status"), 8000)
        elif count > 0:
            self._status_bar.showMessage(tr("updates.available_icon", count=count), 5000)
        else:
            self._status_bar.showMessage(tr("updates.all_current"), 5000)

    def _on_scan_finished(self) -> None:
        """Skanerlash tugaganda chaqiriladi."""
        if self._close_pending:
            return
        total = len(self._apps)
        self._scan_overlay.hide_operation()
        if not self._inventory_ready:
            self._disk_timer.start()
        self._pulse_status_bar(False)
        self._status_bar.showMessage(tr("scan.found", total=total) + " · " + tr("updates.checking"))
        self._start_update_check()

    def _load_icon(self, icon_name: str) -> QIcon:
        """Belgilangan nom yoki yo'l bo'yicha ikonkani yuklaydi."""
        if not icon_name:
            return QIcon.fromTheme("application-x-executable")
        if os.path.isabs(icon_name) and os.path.isfile(icon_name):
            return QIcon(icon_name)
        return QIcon.fromTheme(icon_name, QIcon.fromTheme("application-x-executable"))

    # ── Dasturlar jadvali ──────────────────────────────────────────────────

    def _populate_apps_table(self) -> None:
        """Dasturlar jadvalini to'ldiradi (filtr bilan)."""
        search_text = self._search_input.text().lower().strip()
        source_filter = self._source_filter.currentData()

        filtered: list[App] = []
        for app in self._apps:
            if self._updates_only.isChecked() and not app.has_update:
                continue
            # Qidiruv filtri
            if search_text and search_text not in app.name.lower() and search_text not in app.identifier.lower():
                continue
            # Manba filtri
            if source_filter is not None:
                if app.source != source_filter:
                    continue
            filtered.append(app)

        empty = self._inventory_ready and not filtered
        if self._updates_only.isChecked():
            self._empty_apps.setText(tr("apps.no_updates_match"))
        elif source_filter in self._missing_sources:
            self._empty_apps.setText(tr("source.unavailable", source=source_filter))
        else:
            self._empty_apps.setText(tr("apps.no_match" if self._apps else "apps.empty"))
        self._empty_apps.setVisible(empty)
        self._table_container.setVisible(not empty)
        self._apps_table.clearContents()
        self._apps_table.setRowCount(len(filtered))

        for row, app in enumerate(filtered):
            # Nomi + tafsilotlar (ikonka, versiya, hajm, sana)
            icon = self._load_icon(app.icon)
            info_widget = AppInfoWidget(
                name=app.name,
                icon=icon,
                version=app.version,
                size=app.size,
                date=app.date,
                subtitle=(tr("meter.size", size=app.update_size or tr("unknown")) if app.has_update else ""),
            )
            # Yangilanish bor bo'lsa tooltip qo'shish
            if app.has_update and app.new_version:
                info_widget.setToolTip(
                    tr(
                        "apps.update_tip",
                        new=app.new_version,
                        current=app.version or tr("unknown"),
                    )
                )
            # UserRole uchun hidden item (matn yozilmaydi, chunki info_widget ustma-ust tushib qoladi)
            name_item = QTableWidgetItem("")
            name_item.setData(Qt.ItemDataRole.UserRole, app)
            self._apps_table.setItem(row, 0, name_item)
            name_item.setToolTip(app.name + "\n" + app.identifier)
            self._apps_table.setCellWidget(row, 0, info_widget)

            # Manba badge
            badge_widgets: list[QWidget] = [SourceBadge(app.source)]
            if app.has_update:
                badge_widgets.append(UpdateBadge(app.new_version))
            self._apps_table.setCellWidget(row, 1, self._col_widget(badge_widgets))

            # Amallar
            action_widgets: list[QWidget] = []

            if (app.source, app.identifier) in self._removing_apps:
                badge = OperationBadge("remove")
                action_widgets.append(badge)
                self._apps_table.setCellWidget(
                    row, 2, self._center_widget(badge)
                )
                self._apps_table.setRowHeight(row, 60)
                red_brush = QColor(colors()["danger_bg"])
                name_item.setBackground(red_brush)
                info_widget.setStyleSheet(f"background-color: {colors()['danger_bg']};")
                dummy1 = QTableWidgetItem()
                dummy1.setBackground(red_brush)
                self._apps_table.setItem(row, 1, dummy1)
                dummy2 = QTableWidgetItem()
                dummy2.setBackground(red_brush)
                self._apps_table.setItem(row, 2, dummy2)
                continue
            elif (app.source, app.identifier) in self._updating_apps:
                action_widgets.append(QLabel(tr("progress.update")))
            else:
                if app.has_update:
                    upd_btn = UpdateButton()
                    upd_btn.clicked.connect(partial(self._on_update_app, app))
                    action_widgets.append(upd_btn)
                
                btn = QPushButton(tr("apps.details"))
                btn.clicked.connect(lambda checked=False, r=row: self._on_app_cell_clicked(r, 0))
                action_widgets.append(btn)
                
            if app.has_update:
                self._apps_table.setCellWidget(row, 2, self._col_widget(action_widgets))
                self._apps_table.setRowHeight(row, 80)
                green_brush = QColor(colors()["success_bg"])
                name_item.setBackground(green_brush)

                # Qolgan ustunlar uchun dummy item qo'shib fonini bo'yash
                dummy1 = QTableWidgetItem()
                dummy1.setBackground(green_brush)
                self._apps_table.setItem(row, 1, dummy1)
                dummy2 = QTableWidgetItem()
                dummy2.setBackground(green_brush)
                self._apps_table.setItem(row, 2, dummy2)
            else:
                self._apps_table.setCellWidget(row, 2, self._row_widget(action_widgets))
                self._apps_table.setRowHeight(row, 60)

        # Dasturlar soni
        total = len(self._apps)
        shown = len(filtered)
        if shown == total:
            self._app_count_label.setText(tr("apps.count", total=total))
        else:
            self._app_count_label.setText(f"{shown} / {total}")
        self._app_count_label.setMinimumWidth(self._app_count_label.sizeHint().width())

    def _filter_apps(self) -> None:
        """Qidiruv yoki filtr o'zgarganda jadvalini qayta to'ldiradi."""
        self._populate_apps_table()

    def _on_app_cell_clicked(self, row: int, column: int) -> None:
        """Dastur qatoriga bosilganda batafsil ma'lumot dialogini ochadi."""
        if column == 2:
            return
        item = self._apps_table.item(row, 0)
        if item is None:
            return
        app = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(app, App):
            return
        icon = self._load_icon(app.icon)
        dialog = AppDetailDialog(app, icon, self)
        dialog.launch_requested.connect(lambda: self._launch_app(app))
        dialog.remove_requested.connect(lambda: self._on_remove_app(app, dialog))
        dialog.update_requested.connect(lambda: self._on_update_app(app, dialog))
        dialog.exec()
        dialog.deleteLater()

    # ── Avtoishga tushish jadvali ──────────────────────────────────────────

    def _populate_autostart_table(self) -> None:
        """Avtoishga tushish jadvalini to'ldiradi."""
        entries = self._autostart_entries
        self._autostart_table.setRowCount(len(entries))

        for row, entry in enumerate(entries):
            # Nomi va Yuklanish
            name_text = entry.name
            if entry.is_system:
                name_text += f"  [{tr('autostart.system')}]"
            icon = self._load_icon(entry.icon)
            
            # AppInfoWidget orqali yuklanish vaqtini ko'rsatamiz
            info_widget = AppInfoWidget(
                name=name_text,
                icon=icon,
                subtitle=entry.boot_time or tr("autostart.boot_unknown"),
                size="",
                date="",
            )
            
            name_item = QTableWidgetItem("")
            name_item.setToolTip(
                f"{tr('autostart.file')}: {entry.desktop_path}\n"
                f"{tr('autostart.system_level') if entry.is_system else tr('autostart.user_level')}"
            )
            name_item.setData(Qt.ItemDataRole.UserRole, entry)
            self._autostart_table.setItem(row, 0, name_item)
            self._autostart_table.setCellWidget(row, 0, info_widget)

            # Holati (checkbox)
            checkbox = QCheckBox(tr("autostart.enabled") if entry.enabled else tr("autostart.disabled"))
            checkbox.setChecked(entry.enabled)
            checkbox.setStyleSheet("padding-left: 12px;")
            checkbox.toggled.connect(partial(self._on_toggle_autostart, entry))
            self._autostart_table.setCellWidget(
                row, 1, self._center_widget(checkbox)
            )

            # O'chirish tugmasi
            btn = AutostartRemoveButton()
            btn.clicked.connect(partial(self._on_remove_autostart, entry))
            self._autostart_table.setCellWidget(row, 2, self._center_widget(btn))

            self._autostart_table.setRowHeight(row, 60)

    # ── Amallar ────────────────────────────────────────────────────────────


    def _launch_app(self, app: App) -> None:
        """Dasturni ishga tushiradi."""
        worker = ActionWorker(launch_app, app, self)
        worker.finished.connect(partial(self._on_launch_finished, app))
        worker.start()

    def _on_launch_finished(self, app, success, message):
        if success:
            self._status_bar.showMessage(tr("launch.success", name=app.name), 3000)
        else:
            QMessageBox.warning(
                self,
                tr("launch.title"),
                tr("launch.failed", name=app.name, message=message),
            )

    def _queue_candidates(self):
        return list({(app.source, app.identifier): app for app in self._apps
                     if app.has_update and app.source in {"apt", "snap", "flatpak"}}.values())

    def _choose_update_queue(self):
        if self._operation_busy():
            return
        apps = self._queue_candidates()
        if not apps:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("queue.title"))
        dialog.resize(500, 390)
        layout = QVBoxLayout(dialog)
        info = QLabel(tr("queue.instructions"))
        info.setWordWrap(True)
        layout.addWidget(info)
        choices = QListWidget()
        for app in apps:
            item = QListWidgetItem(f"{app.name} · {app.source.upper()} · {app.new_version}", choices)
            item.setCheckState(Qt.CheckState.Checked)
        layout.addWidget(choices)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        start = buttons.addButton(tr("queue.start"), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def selected():
            return [app for index, app in enumerate(apps)
                    if choices.item(index).checkState() == Qt.CheckState.Checked]

        choices.itemChanged.connect(lambda: start.setEnabled(bool(selected())))
        if dialog.exec():
            self._start_update_queue(selected())
        dialog.deleteLater()

    def _start_update_queue(self, apps):
        if not apps or self._queue_results is not None:
            return
        self._update_queue = list(apps)
        self._queue_results = dict(updated=0, failed=0, skipped=0)
        self._queue_update_btn.setEnabled(False)
        self._advance_update_queue()

    def _advance_update_queue(self):
        if self._queue_results is None:
            return
        if self._close_pending:
            self._update_queue.clear()
            self._queue_results = None
            return
        if self._update_worker and self._update_worker.isRunning():
            QTimer.singleShot(25, self._advance_update_queue)
            return
        if not self._update_queue:
            counts = self._queue_results
            self._queue_results = None
            self._queue_update_btn.setEnabled(bool(self._queue_candidates()))
            if counts["updated"] or counts["failed"]:
                self._start_scan()
            self._status_bar.showMessage(tr("queue.result", **counts), 15000)
            return
        app = self._update_queue.pop(0)

        def skipped(detail):
            category = "failed" if detail else "skipped"
            self._queue_results[category] += 1
            if detail:
                self._add_error(tr("update.error_log", name=app.name, source=app.source) + "\n" + detail)
            QTimer.singleShot(0, self._advance_update_queue)

        self._review_package_action(
            app, "update", self._update_details(app), tr("update.confirm_title"), tr("update.confirm_button"),
            lambda: self._execute_update(app), on_skip=skipped)

    def _update_details(self, app):
        return tr("update.confirm_details", name=app.name, source=app.source.upper(), identifier=app.identifier,
                  current=app.version or tr("unknown"), new=app.new_version or tr("unknown"))

    def _on_update_app(self, app: App, source_dialog: AppDetailDialog | None = None) -> None:
        if (app.source, app.identifier) in self._updating_apps:
            return
        details = self._update_details(app)
        self._review_package_action(app, "update", details, tr("update.confirm_title"), tr("update.confirm_button"), lambda: self._execute_update(app, source_dialog))

    def _execute_update(self, app: App, source_dialog: AppDetailDialog | None = None) -> None:
        # update funksiyasini topish
        from typing import Callable
        update_func: Callable[[str], bool] | None = None
        if app.source == "apt":
            update_func = update_apt_package
        elif app.source == "snap":
            update_func = update_snap_package
        elif app.source == "flatpak":
            update_func = update_flatpak_app
        else:
            self._status_bar.showMessage(tr("update.unsupported", source=app.source.upper()), 5000)
            return

        self._update_meter.start(app.name)
        self._updating_apps.add((app.source, app.identifier))
        self._populate_apps_table()
        self._status_bar.showMessage(tr("update.running", name=app.name))
        self._pulse_status_bar(True)

        if source_dialog is not None and isValid(source_dialog):
            source_dialog.start_operation("update", tr("update.running", name=app.name))

        self._update_worker = UpdateWorker(update_func, app.identifier, app.source, self)
        self._update_worker.finished.connect(
            partial(self._on_update_finished, app, source_dialog)
        )
        self._update_worker.progress_updated.connect(
            partial(self._on_update_progress, app, source_dialog)
        )
        self._update_worker.start()

    def _on_update_progress(
        self, app, source_dialog, phase, percent
    ) -> None:
        self._update_meter.record(phase, percent)
        if source_dialog is not None and isValid(source_dialog):
            source_dialog.update_meter.record(phase, percent)

    def _on_update_finished(
        self, app: App, source_dialog: AppDetailDialog | None, success: bool, detail: str = ""
    ) -> None:
        self._update_meter.finish(success, detail)
        self._updating_apps.discard((app.source, app.identifier))
        self._pulse_status_bar(False)
        if success:
            app.has_update = False
            app.new_version = ""
            msg = tr("update.success", name=app.name)
            if detail:
                msg = tr("queue.partial", name=app.name)
                self._add_error(msg + "\n" + detail)
            self._status_bar.showMessage(f"✓ {msg}", 5000)
            self._success_flash.flash()
        else:
            msg = tr("update.failed", name=app.name)
            self._status_bar.showMessage(f"✗ {msg}", 5000)
            self._add_error(tr("update.error_log", name=app.name, source=app.source) + "\n" + detail)
        if self._queue_results is not None:
            self._queue_results["updated" if success else "failed"] += 1
            QTimer.singleShot(0, self._advance_update_queue)
        elif success:
            self._start_scan()
        if source_dialog is not None and isValid(source_dialog):
            source_dialog.finish_operation(success, msg)
        self._populate_apps_table()

    def _on_remove_app(self, app: App, source_dialog: AppDetailDialog | None = None) -> None:
        if self._operation_busy():
            return
        details = tr("remove.confirm_details", name=app.name, source=app.source.upper(), identifier=app.identifier)
        if app.source == "manual":
            details += "\n\n" + tr("remove.manual_warning")
        if app.source in ("apt", "snap", "flatpak"):
            self._review_package_action(app, "remove", details, tr("remove.confirm_title"), tr("remove.confirm_button"), lambda: self._execute_remove(app, source_dialog))
        elif self._confirm_action(tr("remove.confirm_title"), details, tr("remove.confirm_button")):
            self._execute_remove(app, source_dialog)

    def _execute_remove(self, app: App, source_dialog: AppDetailDialog | None = None) -> None:
        # Manba bo'yicha o'chirish funksiyasini aniqlash
        if app.source == "appimage":
            from core.appimage_manager import remove_appimage, AppImageApp
            appimage_app = AppImageApp(
                name=app.name, file_path=app.identifier,
                desktop_path=app.desktop_path,
                icon_path=app.icon if app.icon and os.path.isfile(app.icon) else None,
                size_bytes=0,
            )

            def _remove_wrapper(identifier):
                return remove_appimage(appimage_app)

            self._removing_apps.add((app.source, app.identifier))
            self._populate_apps_table()
            self._status_bar.showMessage(tr("remove.running", name=app.name))
            self._pulse_status_bar(True)
            if source_dialog is not None and isValid(source_dialog):
                source_dialog.start_operation("remove", tr("remove.running", name=app.name))
            self._remove_worker = ActionWorker(_remove_wrapper, app.identifier, self)
            self._remove_worker.finished.connect(
                partial(self._on_remove_finished, app, source_dialog)
            )
            self._remove_worker.start()
            return

        remove_funcs = {
            "apt": remove_apt_package,
            "snap": remove_snap_package,
            "flatpak": remove_flatpak_app,
            "manual": remove_manual_app,
        }
        func = remove_funcs.get(app.source)
        if not func:
            self._status_bar.showMessage(tr("remove.unknown_source", source=app.source), 5000)
            return

        # Background thread'da o'chirish
        self._removing_apps.add((app.source, app.identifier))
        self._populate_apps_table()
        self._status_bar.showMessage(tr("remove.running", name=app.name))
        self._pulse_status_bar(True)
        if source_dialog is not None and isValid(source_dialog):
            source_dialog.start_operation("remove", tr("remove.running", name=app.name))
        self._remove_worker = ActionWorker(func, app.identifier, self)
        self._remove_worker.finished.connect(
            partial(self._on_remove_finished, app, source_dialog)
        )
        self._remove_worker.start()

    def _on_remove_finished(
        self,
        app: App,
        source_dialog: AppDetailDialog | None,
        success: bool,
        message: str,
    ) -> None:
        """O'chirish tugaganda chaqiriladi."""
        self._removing_apps.discard((app.source, app.identifier))
        self._pulse_status_bar(False)
        if success:
            self._status_bar.showMessage(f"✓  {message}", 5000)
            self._success_flash.flash()
            if source_dialog is not None and isValid(source_dialog):
                source_dialog.finish_operation(True, message, auto_close=True)
            QTimer.singleShot(500, self._start_scan)
        else:
            self._populate_apps_table()
            self._status_bar.showMessage(f"⚠️  {message}", 8000)
            self._add_error(tr("remove.error_log", name=app.name, message=message))
            if source_dialog is not None and isValid(source_dialog):
                source_dialog.finish_operation(False, message)
            else:
                QMessageBox.warning(
                    self,
                    tr("remove.error_title"),
                    tr("remove.failed", name=app.name, message=message),
                )

    # ── Fayldan o'rnatish ─────────────────────────────────────────────────

    def _on_install_file(self) -> None:
        """AppImage, deb yoki arxiv faylni tanlash va o'rnatish."""
        from PySide6.QtWidgets import QFileDialog

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            tr("install.file_title"),
            os.path.expanduser("~/Downloads"),
            tr("install.file_filter"),
        )
        if not file_path:
            return

        self._handle_dropped_file(file_path)

    def _show_install_dialog(self, filename: str) -> None:
        """O'rnatish jarayonini ko'rsatadigan dialog oynasini ochadi."""
        if self._install_dialog:
            self._install_dialog.close()
            self._install_dialog.deleteLater()

        dialog = QDialog(self)
        dialog.setWindowTitle(tr("install.dialog_title"))
        dialog.setMinimumSize(560, 360)
        dialog.setModal(False)

        layout = QVBoxLayout(dialog)
        layout.setSpacing(5)

        title = QLabel(filename)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setFont(system_ui_font(13, bold=True))
        title.setStyleSheet(f"color: {colors()['text']};")
        layout.addWidget(title)

        self._install_status_label = TextSpinnerLabel(tr("install.starting"))
        self._install_status_label.setStyleSheet(
            f"color: {colors()['success']}; font-size: 13px; font-weight: 600;"
        )
        self._install_status_label.start()
        layout.addWidget(self._install_status_label)

        self._install_progress_bar = AnimatedProgressBar("install")
        self._install_progress_bar.setFixedHeight(26)
        layout.addWidget(self._install_progress_bar)

        self._install_terminal = QTextEdit()
        self._install_terminal.document().setMaximumBlockCount(1000)
        self._install_terminal.setObjectName("terminal")
        self._install_terminal.setReadOnly(True)
        self._install_terminal.setStyleSheet(terminal_stylesheet())
        self._install_terminal.setMinimumHeight(200)
        layout.addWidget(self._install_terminal)

        close_btn = QPushButton(tr("install.close"))
        close_btn.setEnabled(False)
        close_btn.clicked.connect(dialog.close)
        self._install_close_btn = close_btn
        layout.addWidget(close_btn, alignment=Qt.AlignmentFlag.AlignRight)

        self._install_dialog = dialog
        dialog.show()
        self._status_bar.showMessage(tr("install.running", filename=filename))

    def _on_install_progress(self, message: str) -> None:
        """O'rnatish bosqichi yangilanganda."""
        if hasattr(self, "_install_status_label"):
            self._install_status_label.set_text(message)
        self._status_bar.showMessage(f"📦  {message}")

    def _on_install_terminal_output(self, text: str) -> None:
        """O'rnatish terminal chiqishini ko'rsatadi."""
        if hasattr(self, "_install_terminal"):
            self._install_terminal.insertPlainText(text)
            self._install_terminal.ensureCursorVisible()

    def _on_install_finished(self, success: bool, message: str) -> None:
        """Fayldan o'rnatish tugaganda."""
        self._clear_archive_stage()
        self._install_file_btn.setEnabled(True)

        if hasattr(self, "_install_progress_bar"):
            if success:
                self._install_progress_bar.set_success()
            else:
                self._install_progress_bar.set_error()

        if hasattr(self, "_install_status_label"):
            self._install_status_label.stop()
            status = tr("install.success") if success else tr("install.failed")
            self._install_status_label.setText(status)
            c = colors()
            self._install_status_label.setStyleSheet(
                f"color: {c['success_text'] if success else c['danger']}; "
                f"font-size: 13px; font-weight: 600;"
            )

        if hasattr(self, "_install_terminal"):
            prefix = "\n✓ " if success else "\n✗ "
            self._install_terminal.insertPlainText(f"{prefix}{message}\n")
            self._install_terminal.ensureCursorVisible()

        if hasattr(self, "_install_close_btn"):
            self._install_close_btn.setEnabled(True)

        if success:
            self._status_bar.showMessage(f"✓  {message}", 5000)
            self._success_flash.flash()
            self._start_scan()
        else:
            self._status_bar.showMessage(f"⚠️  {message}", 8000)
            self._add_error(tr("install.error_log", message=message))
            QMessageBox.warning(
                self,
                tr("install.error_title"),
                tr("install.error_message", message=message),
            )

    def _on_toggle_autostart(self, entry: AutostartEntry, checked: bool) -> None:
        """Avtoishga tushish holatini o'zgartirish."""
        success, message = toggle_autostart(entry, enable=checked)

        if success:
            self._status_bar.showMessage(f"✓  {message}", 5000)
            # Checkbox matnini yangilash
            entry.enabled = checked
        else:
            self._status_bar.showMessage(f"⚠️  {message}", 5000)
            self._add_error(message)
        self._populate_autostart_table()

    def _on_remove_autostart(self, entry: AutostartEntry) -> None:
        """Avtoishga tushish yozuvini olib tashlash."""
        desc = tr("autostart.hide_system") if entry.is_system else tr("autostart.delete")
        reply = QMessageBox.question(
            self,
            tr("autostart.remove_title"),
            tr("autostart.remove_question", name=entry.name, path=entry.desktop_path, action=desc),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        success, message = remove_autostart_entry(entry)
        if success:
            self._status_bar.showMessage(f"✓  {message}", 5000)
            QTimer.singleShot(300, self._start_scan)
        else:
            self._status_bar.showMessage(f"⚠️  {message}", 5000)
            QMessageBox.warning(
                self,
                tr("error.title"),
                tr("autostart.remove_error", message=message),
            )

    def _on_remove_autostart_finished(self, entry: AutostartEntry, success: bool, message: str) -> None:
        """Avtoishga tushishdan o'chirish yakunlanganda."""
        if success:
            self._status_bar.showMessage(f"✓  {message}", 5000)
            self._start_scan()
        else:
            self._status_bar.showMessage(f"⚠️  {message}", 8000)
            self._add_error(tr("autostart.remove_error_log", name=entry.name, message=message))
            QMessageBox.warning(
                self,
                tr("remove.error_title"),
                tr("remove.failed", name=entry.name, message=message),
            )

    # ── Tozalash ───────────────────────────────────────────────────────────

    def _start_cleaning(self) -> None:
        """Tozalash jarayonini boshlaydi."""
        if self._clean_worker and self._clean_worker.isRunning():
            return

        do_apt_cache = self._chk_apt_cache.isChecked()
        do_apt_autoremove = self._chk_apt_autoremove.isChecked()
        do_apt_leftovers = self._chk_apt_leftovers.isChecked()
        do_flatpak = self._chk_flatpak.isChecked()
        do_journal = self._chk_journal.isChecked()
        do_script_residue = self._chk_script_residue.isChecked()

        if not any([do_apt_cache, do_apt_autoremove, do_apt_leftovers, do_flatpak, do_journal, do_script_residue]):
            QMessageBox.information(self, tr("cleaner.no_options_title"), tr("cleaner.no_options"))
            return

        if self._operation_busy():
            return
        options = [self._chk_apt_cache, self._chk_apt_autoremove, self._chk_apt_leftovers, self._chk_flatpak, self._chk_journal]
        selected = ["• " + box.text() + tr("cleaner.each_unknown") for box in options if box.isChecked()]
        if do_script_residue:
            selected.append("• " + self._chk_script_residue.text() + ": " + tr("cleaner.script_residue_scope"))
        selected = "\n".join(selected)
        if not self._confirm_action(tr("cleaner.confirm_title"), tr("cleaner.confirm_details", selected=selected), tr("cleaner.confirm_button")):
            return
        self._clean_results = []
        self._clean_complete = False
        self._clean_change = None
        self._clean_summary.hide()

        # Terminalni tozalaymiz
        self._clean_terminal.clear()
        self._clean_terminal.insertPlainText(tr("cleaner.started_terminal"))

        self._start_clean_btn.setEnabled(False)
        self._start_clean_btn.setText(f"  {tr('cleaner.busy')}")
        self._status_bar.showMessage(tr("cleaner.started"))

        self._clean_worker = CleanWorker(
            do_apt_cache=do_apt_cache,
            do_apt_autoremove=do_apt_autoremove,
            do_apt_leftovers=do_apt_leftovers,
            do_flatpak=do_flatpak,
            do_journal=do_journal,
            parent=self,
            do_script_residue=do_script_residue,
        )
        self._clean_worker.progress.connect(self._on_clean_progress)
        self._clean_worker.terminal_output.connect(self._on_clean_terminal_output)
        self._clean_worker.error_occurred.connect(self._on_clean_error)
        self._clean_worker.finished_step.connect(self._on_clean_finished_step)
        self._clean_worker.finished_all.connect(self._on_clean_finished_all)
        self._clean_worker.start()

    def _on_clean_terminal_output(self, text: str) -> None:
        """Terminal oynasiga qator qo'shadi (Visual buffer optimallashtirishi bilan)."""
        self._clean_terminal.insertPlainText(text)
        self._clean_terminal.ensureCursorVisible()

    def _on_clean_progress(self, message: str) -> None:
        self._status_bar.showMessage(f"⏳  {message}")

    def _on_clean_error(self, message: str) -> None:
        self._add_error(tr("cleaner.error_log", message=message))

    def _on_clean_finished_step(self, success: bool, message: str) -> None:
        self._clean_results.append((success, message))
        self._clean_terminal.insertPlainText(("✓ " if success else "✗ ") + message + "\n")

    def _clean_space_text(self) -> str:
        change = self._clean_change
        if change is None:
            return tr("cleaner.space_unknown")
        key = "cleaner.space_freed" if change >= 0 else "cleaner.space_decreased"
        return tr(key, amount=format_bytes(abs(change)))

    def _on_clean_finished_all(self, change=None) -> None:
        self._disk_timer.start()
        self._start_clean_btn.setEnabled(True)
        self._start_clean_btn.setText(f"  {tr('cleaner.start')}")
        self._clean_complete = True
        self._clean_change = change
        space = self._clean_space_text()
        self._clean_summary.setText(space)
        self._clean_summary.setToolTip(tr("cleaner.space_note"))
        self._clean_summary.show()
        self._on_clean_terminal_output("\n" + space + "\n")
        failures = sum(not success for success, _ in self._clean_results)
        total = len(self._clean_results)
        outcome = (tr("cleaner.partial_result", failed=failures, total=total) if failures
                   else tr("cleaner.success_result", total=total))
        self._status_bar.showMessage(space + " · " + outcome, 10000)
        show = QMessageBox.warning if failures else QMessageBox.information
        show(self, tr("cleaner.result_title"), outcome + "\n\n" + space
             + ("\n" + tr("cleaner.space_note") if change is not None else ""))

    # ── Yordamchi ──────────────────────────────────────────────────────────

    @staticmethod
    def _col_widget(widgets: list) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(4)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for w in widgets:
            layout.addWidget(w)
        return container

    @staticmethod
    def _row_widget(widgets: list[QWidget]) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for w in widgets:
            layout.addWidget(w)
        return container

    @staticmethod
    def _center_widget(widget: QWidget) -> QWidget:
        """Widgetni markazlashtirilgan konteynerga o'raydi."""
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(widget)
        return container

    # ── Xatoliklar Tab'i Yordamchi Funksiyalari ────────────────────────────

    def _add_error(self, message: str) -> None:
        """Xatoliklar ro'yxatiga yangi xatolik qo'shadi va log faylga yozadi."""
        from core.logger import get_logger
        get_logger().error(message)

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        full_message = f"[{timestamp}] {message}"
        
        self._errors.append(full_message)
        self._errors_list.addItem(full_message)
        self._copy_errors_btn.setEnabled(True)
        self._copy_all_errors_btn.setEnabled(True)
        
        # Tab nomini yangilash (agar xatoliklar bo'lsa)
        count = len(self._errors)
        self._set_tab_title(self._TAB_ERRORS, self._errors_tab_title())

    def _show_errors_menu(self, pos) -> None:
        if not self._errors:
            return
        item = self._errors_list.itemAt(pos)
        if item is not None and not item.isSelected():
            self._errors_list.setCurrentItem(item)
        menu = QMenu(self._errors_list)
        selected = menu.addAction(tr("errors.copy_selected"))
        selected.setEnabled(bool(self._errors_list.selectedItems()))
        selected.triggered.connect(self._copy_errors)
        all_errors = menu.addAction(tr("errors.copy_all"))
        all_errors.triggered.connect(lambda: self._copy_errors(copy_all=True))
        menu.exec(self._errors_list.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _copy_errors(self, *, copy_all=False):

        rows = sorted(index.row() for index in self._errors_list.selectedIndexes())
        entries = [self._errors_list.item(row).text() for row in rows] if rows and not copy_all else self._errors
        if entries:
            QApplication.clipboard().setText("\n".join(entries))
            self._status_bar.showMessage(tr("errors.copied", count=len(entries)), 3000)

    def _clear_errors(self) -> None:
        """Xatoliklar ro'yxatini tozalaydi."""
        self._errors.clear()
        self._errors_list.clear()
        self._copy_errors_btn.setEnabled(False)
        self._copy_all_errors_btn.setEnabled(False)
        self._set_tab_title(self._TAB_ERRORS, self._errors_tab_title())

    def _pulse_status_bar(self, active: bool) -> None:
        """Status bar matnini pulsatsiya qilish."""
        if active:
            if self._status_pulse is None:
                self._status_pulse = PulseAnimator(self._status_bar, min_opacity=0.5)
            self._status_pulse.start()
        elif self._status_pulse is not None:
            self._status_pulse.stop()

    # ── Drag & Drop Event Handlers ──────────────────────────────────────────

    def dragEnterEvent(self, event) -> None:
        """Fayl sudrab kelinganda uni tekshiradi."""
        mime = event.mimeData()
        if mime.hasUrls():
            urls = mime.urls()
            if len(urls) == 1:
                path = urls[0].toLocalFile()
                if path.lower().endswith((".deb", ".appimage", *ARCHIVE_SUFFIXES)):
                    event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        """Fayl tashlanganda uni o'rnatadi/yangilaydi."""
        mime = event.mimeData()
        if mime.hasUrls():
            urls = mime.urls()
            if len(urls) == 1:
                file_path = urls[0].toLocalFile()
                if os.path.isfile(file_path):
                    self._handle_dropped_file(file_path)

    def _handle_dropped_file(self, file_path: str) -> None:
        """One review flow for file chooser and drag-and-drop."""
        if self._operation_busy():
            return
        if not os.path.isfile(file_path):
            QMessageBox.warning(self, tr("error.title"), tr("install.file_missing"))
            return
        filename = os.path.basename(file_path)
        if filename.lower().endswith(ARCHIVE_SUFFIXES):
            self._planning = True
            try:
                self._archive_stage = tempfile.TemporaryDirectory(prefix="dam_review_")
            except OSError as exc:
                self._planning = False
                QMessageBox.warning(self, tr("error.title"), str(exc))
                return
            self._status_bar.showMessage(tr("archive.reading"))
            self._archive_worker = ArchiveReviewWorker(file_path, self._archive_stage.name, self)
            self._archive_worker.ready.connect(partial(self._review_archive, file_path))
            self._archive_worker.start()
            return
        if not filename.lower().endswith((".appimage", ".deb")):
            QMessageBox.warning(self, tr("error.title"), tr("install.unsupported"))
            return
        if filename.lower().endswith(".appimage"):
            from core.appimage_manager import APPIMAGE_DIR
            if os.path.lexists(os.path.join(APPIMAGE_DIR, filename)):
                QMessageBox.warning(self, tr("install.conflict_title"), tr("install.conflict", filename=filename))
                return
        try:
            size = os.path.getsize(file_path)
        except OSError:
            QMessageBox.warning(self, tr("error.title"), tr("install.file_missing"))
            return
        details = tr("install.confirm_details", path=os.path.abspath(file_path), size=size)
        if filename.lower().endswith(".appimage"):
            details = tr("appimage.confirm", path=file_path, dest=os.path.join(APPIMAGE_DIR, filename), size=size)
        if not self._confirm_action(tr("install.confirm_title"), details, tr("install.confirm_button")):
            return
        self._begin_install(file_path)

    def _clear_archive_stage(self):
        if self._archive_stage:
            self._archive_stage.cleanup()
            self._archive_stage = None

    def _review_archive(self, path, packages, error):
        started = False
        try:
            if self._close_pending:
                return
            if error:
                QMessageBox.warning(self, tr("error.title"), error)
                return
            dialog = QDialog(self)
            dialog.setWindowTitle(tr("archive.select"))
            dialog.resize(560, 400)
            layout = QVBoxLayout(dialog)
            label = QLabel(tr("archive.review"))
            label.setWordWrap(True)
            layout.addWidget(label)
            choices = QListWidget()
            for package in packages:
                item = QListWidgetItem(os.path.relpath(package, self._archive_stage.name), choices)
                item.setCheckState(Qt.CheckState.Checked)
            layout.addWidget(choices)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
            install = buttons.addButton(tr("install.confirm_button"), QDialogButtonBox.ButtonRole.AcceptRole)
            buttons.rejected.connect(dialog.reject)
            buttons.accepted.connect(dialog.accept)
            choices.itemChanged.connect(lambda: install.setEnabled(any(
                choices.item(i).checkState() == Qt.CheckState.Checked for i in range(choices.count()))))
            layout.addWidget(buttons)
            accepted = dialog.exec()
            dialog.deleteLater()
            if accepted:
                selected = [pkg for i, pkg in enumerate(packages)
                            if choices.item(i).checkState() == Qt.CheckState.Checked]
                if selected:
                    self._begin_install(path, selected)
                    started = True
                    return
        finally:
            self._planning = False
            if not started:
                self._clear_archive_stage()
                self._status_bar.showMessage(tr("ready"))

    def _begin_install(self, file_path, packages=None):
        self._show_install_dialog(os.path.basename(file_path))
        self._install_file_btn.setEnabled(False)
        self._install_worker = InstallWorker(file_path, self, packages)
        self._install_worker.progress.connect(self._on_install_progress)
        self._install_worker.terminal_output.connect(self._on_install_terminal_output)
        self._install_worker.finished.connect(self._on_install_finished)
        self._install_worker.start()
