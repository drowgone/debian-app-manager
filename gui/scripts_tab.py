"""User CLI tools, package ownership and project relationships."""
import json
import shlex
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from PySide6.QtCore import QPoint, QSize, QSettings, QSignalBlocker, QThread, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QFont, QIcon, QTextOption
from PySide6.QtWidgets import (QCheckBox, QInputDialog, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from core.scanner import apt_app_packages, apt_desktop_packages
from core.scripts import canonical, declared, operate, scan
from core.updater import display_size
from core.scripts_catalog import (apt_inventory, bounded_registry_check, check_updates, discover_projects,
                                  read_cache, visible, write_cache)
from gui.script_graph import ScriptGraph
from gui.app_detail_dialog import AppDetailDialog
from gui.layout_helpers import CardFrame, SectionHeader
from gui.animations import FadeAnimator, OperationOverlay, OverlayContainer, SuccessFlash
from gui.widgets import UpdateButton, RemoveButton
from gui.update_meter import UpdateMeter
from gui.i18n import tr
from gui.theme import TAB_ICONS

ROLE = Qt.ItemDataRole.UserRole
SCAN_PHASES = {"scripts.read_cache", "scripts.scan_local"}
SOURCES = (
    ("APT", "APT · Debian"),
    ("pip", "Python · pip"), ("pipx", "Python · pipx"), ("uv", "Python · uv"),
    ("npm", "JavaScript · npm"), ("Cargo", "Rust · Cargo"), ("RubyGems", "Ruby · RubyGems"),
    ("script", ""),
)

FILTER_GROUPS = {
    "APT":("apt","APT · Debian"),
    "pip":("python","Python"), "pipx":("python","Python"), "uv":("python","Python"),
    "npm":("javascript","JavaScript"), "Cargo":("rust","Rust"), "RubyGems":("ruby","Ruby"),
}


def filter_key(source):
    return FILTER_GROUPS.get(source, ("",""))[0]

def source_label(source):
    return tr("scripts.standalone") if source == "script" else dict(SOURCES).get(source, source)



class ZoomableToolTree(QTreeWidget):
    """Zoom only the inventory; ordinary wheel events keep normal scrolling."""
    zoom_changed = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self.zoom_step = 0
        self.wheel_remainder = 0.0
        self.base_icon = QSize(16,16)
        self.base_font = None

    def set_zoom(self, step):
        step = max(-3,min(8,step))
        if step == self.zoom_step:
            return
        top = self.itemAt(QPoint(4,4))
        self.zoom_step = step
        if self.base_font is None:
            self.base_font = QFont(self.font())
        base = QFont(self.base_font)
        factor = 1 + step*.10
        if base.pixelSize() > 0:
            base.setPixelSize(max(1,round(base.pixelSize()*factor)))
        else:
            base.setPointSizeF(max(1,base.pointSizeF()*factor))
        self.setFont(base)
        self.setIconSize(QSize(round(self.base_icon.width()*factor),round(self.base_icon.height()*factor)))
        self.doItemsLayout()
        if top is not None:
            self.scrollToItem(top,QTreeWidget.ScrollHint.PositionAtTop)
        self.zoom_changed.emit(step)

    def wheelEvent(self,event):
        if not (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self.wheel_remainder = 0.0
            super().wheelEvent(event)
            return
        angle, pixels = event.angleDelta().y(), event.pixelDelta().y()
        if not (angle or pixels):
            super().wheelEvent(event)
            return
        amount = angle/120 if angle else pixels/45
        if amount * self.wheel_remainder < 0:
            self.wheel_remainder = 0.0
        self.wheel_remainder += amount
        steps = int(self.wheel_remainder)
        if steps:
            self.wheel_remainder -= steps
            self.set_zoom(self.zoom_step+steps)
        event.accept()

    def keyPressEvent(self,event):
        if event.key()==Qt.Key.Key_0 and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.set_zoom(0)
            event.accept()
            return
        super().keyPressEvent(event)


class CompactActionStack(QStackedWidget):
    """Size the bottom slot to its visible page, not the taller hidden page."""

    def sizeHint(self):
        page=self.currentWidget()
        return page.sizeHint().expandedTo(page.minimumSize()) if page is not None else super().sizeHint()

    def minimumSizeHint(self):
        page=self.currentWidget()
        return page.minimumSizeHint().expandedTo(page.minimumSize()) if page is not None else super().minimumSizeHint()


class ScriptJob(QThread):
    progress = Signal(str,object)

    def __init__(self, function, parent, reports=False):
        super().__init__(parent)
        self.function = function
        self.reports = reports
        self.error = ""
        self.result = None

    def run(self):
        try:
            self.result = self.function(self.progress.emit) if self.reports else self.function()
        except Exception as exc:
            self.error = str(exc)


def inventory(projects, desktop, online=False, previous=None, refresh_updates=True, blacklist=()):
    roots = discover_projects(projects)
    tools, warnings = scan(roots, desktop)
    graphical = apt_desktop_packages()
    try:
        tools.extend(t for t in apt_inventory(headless_only=True) if t.name.partition(":")[0] not in graphical)
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        warnings.append(f"APT · {exc}")
    manifests = {}
    for path in roots:
        try:
            manifests[path] = declared(path)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            warnings.append(f"{path}: {exc}")
    updates = {key:info for key,info in (previous or {}).items()}
    if refresh_updates:
        latest, notices = check_updates([t for t in tools if visible(t,True,blacklist)], online)
        if not notices:
            updates = latest if online else {**{k:v for k,v in updates.items() if not k.startswith('["APT",')}, **latest}
        else:
            updates.update(latest)
        warnings.extend(notices)
    updates = {t.key: updates[t.key] for t in tools if t.key in updates and updates[t.key].version != t.version}
    write_cache(tools, manifests, updates)
    return tools, manifests, warnings, updates


class ScriptsTab(QWidget):
    refresh_state_changed = Signal()
    inventory_scanned = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.settings = QSettings("Donegrow", "DebianAppManager")
        self.projects = self.settings.value("scripts/projects", [], type=list)
        try:
            saved_links = json.loads(self.settings.value("scripts/links", "{}"))
            self.links = {
                key: {target: label for target, label in items.items()
                      if target.split(":", 1)[0] in ("app", "tool", "project") and isinstance(label, str)}
                for key, items in saved_links.items() if isinstance(items, dict)
            } if isinstance(saved_links, dict) else {}
        except (ValueError, TypeError):
            self.links = {}

        self.tools = {}
        self.manifests = {}
        self.updates = {}
        self.online = self.settings.value("scripts/online", False, type=bool)
        self.show_system = self.settings.value("scripts/system", False, type=bool)
        self.blacklist = self.settings.value("scripts/blacklist", [], type=list)
        self.hidden_sources = set(self.settings.value("scripts/hidden_sources", [], type=list))
        self.interval = min(1440,max(0,self.settings.value("scripts/interval", 0, type=int)))
        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.reload() if self.isVisible() and not self.job else None)
        self.timer.setInterval(max(1,self.interval)*60000)
        if self.interval:
            self.timer.start()
        self.cache_loaded = False
        self.detail_jobs = set()
        self.check_requested = True
        self.registry_job = None
        self.registry_cancel = None
        self.registry_pending = False
        self.registry_state = ""
        self.job_phase = ""
        self.relation_cache = {}
        self.job = None
        self.mutating = False
        self.update_queue = []
        self.queue_result = None
        self.cancel_requested = Event()
        self.dirty = True
        self.warnings = []
        self.app_scripts = {}
        self.desktop_commands = set()
        self.apps = []
        self.apt_apps = set()
        self.dependents = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,3,0,0)
        layout.setSpacing(0)
        self.header = SectionHeader(tr("scripts.title"), icon_name=TAB_ICONS["scripts"], parent=self)
        self.header.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Fixed)
        layout.addWidget(self.header)
        layout.addSpacing(5)
        self.toolbar=QWidget(self)
        self.toolbar.setObjectName("scriptsToolbar")
        self.toolbar.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Fixed)
        toolbar_layout=QHBoxLayout(self.toolbar)
        toolbar_layout.setContentsMargins(0,0,0,0)
        toolbar_layout.setSpacing(5)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.sort = QComboBox()
        self.sort_reverse = QPushButton()
        self.sort_reverse.setFixedWidth(34)
        self.sort_reverse.setAutoDefault(False)
        self.sort_flipped = False
        self.sort_reverse.clicked.connect(self.reverse_sort)
        self.source_filter = QComboBox()
        old_source=self.settings.value("scripts/source","")
        self.preferred_language=self.settings.value("scripts/language",filter_key(old_source))
        self.only_updates = QCheckBox()

        self.project = QPushButton()
        self.project_menu = QMenu(self.project)
        self.project.setMenu(self.project_menu)
        self.project_menu.aboutToShow.connect(self.project_actions)
        self.search.setMinimumWidth(96)
        self.search.setMaximumWidth(245)
        self.search.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed)
        self.source_filter.setFixedWidth(146)
        self.sort.setFixedWidth(110)
        self.summary=QLabel()
        self.summary.setObjectName("scriptsSummary")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setAlignment(Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter)
        self.summary.setSizePolicy(QSizePolicy.Policy.Fixed,QSizePolicy.Policy.Fixed)
        self.summary.setFixedSize(88,24)
        for widget in (self.search,self.source_filter,self.sort,self.sort_reverse,self.only_updates,self.project):
            widget.setFixedHeight(30)
            toolbar_layout.addWidget(widget,int(widget is self.search))
        toolbar_layout.addStretch()
        toolbar_layout.addWidget(self.summary)
        layout.addWidget(self.toolbar)
        layout.addSpacing(5)  # Match the Apps toolbar-to-card gap.
        self.tree = ZoomableToolTree(self)
        self.tree.zoom_changed.connect(lambda step: self.settings.setValue("scripts/list_zoom",step))
        QTimer.singleShot(0, self.restore_list_zoom)
        self.tree.setUniformRowHeights(True)
        self.tree.setHeaderHidden(False)
        self.tree.setIconSize(QSize(32,32))
        self.tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.tree.setRootIsDecorated(False)
        self.tree.setAllColumnsShowFocus(True)
        self.tree.setObjectName("scriptInventory")
        self.tree.setAlternatingRowColors(True)
        self.tree.setColumnCount(5)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(1, 155)
        self.tree.setColumnWidth(2, 90)
        self.tree.setColumnWidth(3, 94)
        self.tree.setColumnWidth(4, 135)
        self.table_card=CardFrame()
        self.table_card._layout.setContentsMargins(1,1,1,1)
        self.success_flash=SuccessFlash()
        self.scan_overlay=OperationOverlay()
        self.table_card.add_widget(OverlayContainer(self.tree,self.scan_overlay,self.success_flash),stretch=1)
        layout.addWidget(self.table_card,1)
        self.info = QPlainTextEdit(self)
        self.info.setObjectName("scriptDetails")
        self.info.setReadOnly(True)
        self.info.setUndoRedoEnabled(False)
        self.info.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.info.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.info.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.last_queue_summary = ""
        self.bottom_panel = QWidget(self)
        bottom = QHBoxLayout(self.bottom_panel)
        bottom.setContentsMargins(0,0,0,0)
        bottom.setSpacing(8)
        self.info_stack=CompactActionStack(self.bottom_panel)
        self.info_stack.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Fixed)
        self.info_stack.addWidget(self.info)
        self.update_meter=UpdateMeter(self.info_stack)
        self.update_meter.title.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        # The editor's preferred height is much larger than its visible panel.
        # Fix the slot itself so the list doesn't lose space or jump on update.
        self.info_stack.setFixedHeight(max(68, self.info.fontMetrics().lineSpacing()*3+14,
                                           self.update_meter.minimumSizeHint().height()))
        self.info_stack.addWidget(self.update_meter)
        bottom.addWidget(self.info_stack,1)

        # The action area keeps the same position while switching to Cancel.
        self.action_stack = CompactActionStack(self)
        self.action_stack.currentChanged.connect(lambda _:self.action_stack.updateGeometry())
        self.action_stack.setSizePolicy(QSizePolicy.Policy.Fixed,QSizePolicy.Policy.Fixed)
        self.actions_panel = QWidget(self.action_stack)
        panel_layout = QVBoxLayout(self.actions_panel)
        panel_layout.setContentsMargins(0,0,0,0)
        panel_layout.setSpacing(3)
        self.update=UpdateButton()
        self.remove=RemoveButton()
        for button in (self.update,self.remove):
            button.setFixedHeight(32)
            panel_layout.addWidget(button)
        self.cancel_update=QPushButton()
        self.cancel_update.setFixedWidth(112)
        self.cancel_update.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_update.clicked.connect(self.cancel_queue)
        self.action_stack.addWidget(self.actions_panel)
        self.action_stack.addWidget(self.cancel_update)
        bottom.addWidget(self.action_stack,0,Qt.AlignmentFlag.AlignVCenter)
        layout.addSpacing(4)
        layout.addWidget(self.bottom_panel)
        self.update.clicked.connect(lambda: self.act("update"))
        self.remove.clicked.connect(lambda: self.act("remove"))
        self.tree.currentItemChanged.connect(self.selection)
        self.tree.itemActivated.connect(lambda node, _: self.details(self.tools.get(node.data(0,ROLE))))
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.row_menu)
        self.only_updates.toggled.connect(self.render)
        self.only_updates.setChecked(self.settings.value("scripts/only_updates",False,type=bool))
        self.search.textChanged.connect(self.render)
        self.sort.currentIndexChanged.connect(self.sort_changed)
        self.source_filter.currentIndexChanged.connect(self.language_changed)
        self.translate()
        self.restore_sort()
        self.only_updates.toggled.connect(self.save_view)

    def restore_list_zoom(self):
        self.tree.set_zoom(self.settings.value("scripts/list_zoom",0,type=int))

    def save_view(self,*_):
        self.settings.setValue("scripts/sort_key", self.sort.currentData())
        self.settings.setValue("scripts/sort_flipped", self.sort_flipped)
        self.settings.setValue("scripts/language",self.preferred_language)
        self.settings.setValue("scripts/only_updates",self.only_updates.isChecked())

    def restore_sort(self):
        key = self.settings.value("scripts/sort_key", "")
        if self.sort.findData(key) >= 0:
            flipped = self.settings.value("scripts/sort_flipped", False, type=bool)
        else:
            old = self.settings.value("scripts/sort",0,type=int)
            key,flipped = {0:("name",False),1:("date",False),2:("size",False),
                           3:("size",True),4:("name",True)}.get(old,("name",False))
        with QSignalBlocker(self.sort):
            self.sort.setCurrentIndex(self.sort.findData(key))
        self.sort_flipped = flipped
        self.sync_sort_button()
        self.render()

    def sort_changed(self,*_):
        self.sort_flipped = False
        self.sync_sort_button()
        self.save_view()
        self.render()

    def reverse_sort(self,*_):
        self.sort_flipped = not self.sort_flipped
        self.sync_sort_button()
        self.save_view()
        self.render()

    def descending(self):
        return (self.sort.currentData() in ("size","date")) != self.sort_flipped

    def sync_sort_button(self):
        label = tr("scripts.descending" if self.descending() else "scripts.ascending")
        self.sort_reverse.setText("↓" if self.descending() else "↑")
        self.sort_reverse.setToolTip(label + " · " + tr("scripts.reverse_sort"))
        self.sort_reverse.setAccessibleName(tr("scripts.reverse_sort") + ": " + label)

    def language_changed(self,*_):
        self.preferred_language=self.source_filter.currentData() or ""
        self.save_view()
        self.render()

    def update_languages(self):
        options = dict(FILTER_GROUPS[t.source] for t in self.tools.values()
                       if t.source in FILTER_GROUPS and self.allows(t))
        with QSignalBlocker(self.source_filter):
            self.source_filter.clear()
            self.source_filter.addItem(tr("scripts.languages_all"),"")
            for key,label in sorted(options.items(),key=lambda item:item[1].casefold()):
                self.source_filter.addItem(label,key)
            self.source_filter.setCurrentIndex(max(0,self.source_filter.findData(self.preferred_language)))
        self.source_filter.setEnabled(bool(options))

    def translate(self):
        self.header.set_text(tr("scripts.title"))
        if self.job_phase in SCAN_PHASES:
            self.scan_overlay.update_operation(tr("progress.scan"), tr(self.job_phase))
        old_key = self.sort.currentData()
        with QSignalBlocker(self.sort):
            self.sort.clear()
            for key,label in (("name","sort_name"),("date","sort_date"),("size","size")):
                self.sort.addItem(tr("scripts."+label),key)
            self.sort.setCurrentIndex(max(0,self.sort.findData(old_key)))
        self.sync_sort_button()
        self.search.setPlaceholderText(tr("scripts.search_short"))
        self.search.setToolTip(tr("scripts.search"))
        self.search.setAccessibleName(tr("scripts.search"))
        self.source_filter.setAccessibleName(tr("scripts.languages_all"))
        self.sort.setAccessibleName(tr("scripts.sort_label"))
        self.only_updates.setText(tr("scripts.updates_compact"))
        self.only_updates.setToolTip(tr("scripts.updates_only"))
        self.only_updates.setAccessibleName(tr("scripts.updates_only"))
        self.info.setAccessibleName(tr("scripts.details"))
        self.tree.setAccessibleDescription(tr("scripts.list_zoom_hint"))
        self.tree.setHeaderLabels([tr("scripts." + k) for k in ("package", "description_column", "version", "size", "date")])
        for button, key in ((self.project, "projects"), (self.update, "update"), (self.remove, "remove_short")):
            button.setText(tr("scripts." + key))
        self.cancel_update.setText(tr("operation.cancel"))
        self.update_meter.refresh()
        self.render()

    def showEvent(self, event):
        super().showEvent(event)
        if self.dirty:
            self.refresh()

    def invalidate(self, apps):
        self.apps = apps
        apt_apps = apt_app_packages(apps)
        if self.apt_apps != apt_apps:
            self.apt_apps = apt_apps
            if self.tools:
                self.render()
        self.dirty = True
        if self.isVisible():
            self.refresh()

    def can_reload(self):
        return self.job is None and self.queue_result is None

    def reload(self, *_):
        self.check_requested = True
        self.dirty = True
        self.refresh()

    def refresh(self):
        if self.job or self.queue_result is not None:
            self.dirty = True
            return
        self.dirty = False
        desktop = set()
        self.app_scripts = {}
        for app in self.apps:
            try:
                argv = shlex.split(app.exec_line)
            except ValueError:
                continue
            if argv:
                launcher = shutil.which(argv[0]) or argv[0]
                if Path(launcher).is_absolute():
                    desktop.add(str(Path(launcher)))
                    try:
                        desktop.add(str(Path(launcher).resolve()))
                    except (OSError, RuntimeError):
                        pass
                for arg in argv[1:]:
                    if Path(arg).is_absolute():
                        key = "app:" + app.source + ":" + app.identifier
                        self.app_scripts.setdefault(arg, {})[key] = app.name
                        try:
                            self.app_scripts.setdefault(str(Path(arg).resolve()), {})[key] = app.name
                        except (OSError, RuntimeError):
                            pass
        projects = tuple(self.projects)
        self.desktop_commands = desktop
        self.relation_cache.clear()
        if not self.cache_loaded and not self.tools:
            self.cache_loaded = True
            def show_cache():
                tools, manifests, changes = read_cache()
                # Reclassify APT against current installed files before displaying it.
                tools = [tool for tool in tools if tool.source != "APT"]
                return tools, manifests, [], changes
            def cached(job):
                self.loaded(job)
                self.dirty = True
            self.start(show_cache,cached,phase="scripts.read_cache")
            return
        requested,self.check_requested = self.check_requested,False
        previous = dict(self.updates)
        rules = tuple(self.blacklist)
        if requested and self.online:
            self.registry_pending = True
        self.start(lambda: inventory(projects, desktop, False, previous, requested, rules),
                   self.local_loaded,phase="scripts.scan_local")

    def local_loaded(self, job):
        self.loaded(job)
        if not job.error:
            self.inventory_scanned.emit()

    def start(self, function, callback, *, reports=False, phase="scripts.package_action"):
        self.job_phase = phase
        self.job = ScriptJob(function, self, reports=reports)
        if reports:
            self.job.progress.connect(self.update_meter.record)
        scanning = phase in SCAN_PHASES
        if scanning:
            self.scan_overlay.show_operation(tr("progress.scan"), tr(phase))
        def finished():
            job = self.job
            self.job = None
            self.job_phase = ""
            self.mutating = self.queue_result is not None
            try:
                callback(job)
            finally:
                job.deleteLater()
                self.selection()
                if not self.window._close_pending and self.dirty and self.queue_result is None:
                    self.refresh()
                if scanning and self.job_phase not in SCAN_PHASES:
                    self.scan_overlay.hide_operation()
                if not self.window._close_pending:
                    self.start_registry_check()
        self.job.finished.connect(finished)
        self.job.start()
        self.selection()

    def cancel_registry_check(self):
        self.registry_pending = False
        if self.registry_cancel is not None:
            self.registry_cancel.set()

    def start_registry_check(self):
        if (self.window._close_pending or not self.online or not self.registry_pending or self.registry_job is not None
                or self.job is not None or self.queue_result is not None):
            return
        self.registry_pending=False
        tools=[t for t in self.tools.values() if self.allows(t) and t.registry
               and not t.system and t.source not in ("APT","script") and not t.name.startswith("@")]
        if not tools:
            self.registry_state=""
            self.selection()
            return
        snapshot={t.key:t.version for t in tools}
        cancelled = Event()
        job=ScriptJob(lambda:bounded_registry_check(tools, cancelled=cancelled.is_set),self)
        self.registry_cancel=cancelled
        self.registry_job=job
        self.registry_state="scripts.scan_registry"
        self.selection()

        def finished():
            self.registry_job=None
            self.registry_cancel=None
            if cancelled.is_set() or self.window._close_pending:
                self.registry_state=""
                job.deleteLater()
                return
            changes,notices=job.result if not job.error and job.result else ({},[job.error])
            job.deleteLater()
            if self.online:
                matching={key for key,version in snapshot.items()
                          if key in self.tools and self.tools[key].version==version}
                if not notices:
                    for key in matching:
                        self.updates.pop(key,None)
                self.updates.update({k:v for k,v in changes.items() if k in matching})
                self.registry_state="scripts.registry_incomplete" if notices else ""
                if changes and self.job is None:
                    write_cache(self.tools.values(),self.manifests,self.updates)
                self.render()
            else:
                self.registry_state=""
                self.selection()
            if not self.window._close_pending:
                self.start_registry_check()
        job.finished.connect(finished)
        job.start()

    def loaded(self, job):
        if job.error:
            self.warnings = [job.error]
        else:
            tools, self.manifests, self.warnings, *updates = job.result
            if updates:
                self.updates = updates[0]
            self.relation_cache.clear()
            self.tools = {t.key: t for t in tools}
            self.dependents = {}
            for consumer in tools:
                for req in set(consumer.requires):
                    key = (consumer.source, consumer.scope, req)
                    self.dependents.setdefault(key, []).append(consumer)
        if self.warnings:
            from core.logger import get_logger
            get_logger().warning("Scripts: %s", self.warnings[0])
        self.render()

    def project_actions(self):
        self.project_menu.clear()
        self.project_menu.addAction(tr("scripts.add"), self.add_project)
        prefs = self.project_menu.addMenu(tr("scripts.options"))
        system = prefs.addAction(tr("scripts.show_system"))
        system.setCheckable(True)
        system.setChecked(self.show_system)
        system.toggled.connect(self.set_system)
        online = prefs.addAction(tr("scripts.check_online"))
        online.setCheckable(True)
        online.setChecked(self.online)
        online.toggled.connect(self.set_online)
        sources = prefs.addMenu(tr("scripts.sources"))
        for source,_ in SOURCES:
            action = sources.addAction(source_label(source))
            action.setCheckable(True)
            action.setChecked(source not in self.hidden_sources)
            action.toggled.connect(lambda checked, source=source: self.set_source_visible(source,checked))
        prefs.addAction(tr("scripts.blacklist"), self.edit_blacklist)
        prefs.addAction(tr("scripts.interval"), self.edit_interval)
        if self.projects:
            forget = self.project_menu.addMenu(tr("scripts.forget"))
            for path in self.projects:
                forget.addAction(path, lambda checked=False, p=path: self.forget_project(p))

    def set_source_visible(self,source,value):
        if value:
            self.hidden_sources.discard(source)
        else:
            self.hidden_sources.add(source)
        self.settings.setValue("scripts/hidden_sources", sorted(self.hidden_sources))
        self.render()

    def allows(self,tool):
        if tool.source == "APT" and tool.name.partition(":")[0] in self.apt_apps:
            return False
        return tool.source not in self.hidden_sources and visible(tool,self.show_system,self.blacklist)

    def set_system(self,value):
        self.show_system = value
        self.settings.setValue("scripts/system",value)
        self.render()

    def set_online(self,value):
        if value and QMessageBox.question(self,tr("scripts.check_online"),tr("scripts.registry_notice"),
                                          defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.online = value
        if not value:
            self.registry_pending=False
            self.registry_state=""
        self.settings.setValue("scripts/online",value)
        self.reload()

    def edit_blacklist(self):
        rules, accepted = QInputDialog.getMultiLineText(self,tr("scripts.blacklist"),
                                                        tr("scripts.blacklist_hint"),"\n".join(self.blacklist))
        if accepted:
            self.blacklist = [line.strip() for line in rules.splitlines() if line.strip()]
            self.settings.setValue("scripts/blacklist",self.blacklist)
            self.render()

    def edit_interval(self):
        value, accepted = QInputDialog.getInt(self,tr("scripts.interval"),tr("scripts.interval_hint"),self.interval,0,1440)
        if accepted:
            self.interval = value
            self.settings.setValue("scripts/interval",value)
            self.timer.stop()
            if value:
                self.timer.start(value*60000)

    def forget_project(self, path):
        self.projects.remove(path)
        for links in self.links.values():
            links.pop("project:" + path, None)
        self.settings.setValue("scripts/projects", self.projects)
        self.settings.setValue("scripts/links", json.dumps(self.links, ensure_ascii=False))
        self.relation_cache.clear()
        self.refresh()

    def add_project(self):
        path = QFileDialog.getExistingDirectory(self, tr("scripts.add"), str(Path.home()))
        if path:
            try:
                path = str(Path(path).resolve(strict=True))
            except (OSError, RuntimeError):
                return
        if path and path not in self.projects:
            self.projects.append(path)
            self.settings.setValue("scripts/projects", self.projects)
            self.refresh()

    def relations(self, tool):
        if tool.key in self.relation_cache:
            return self.relation_cache[tool.key]
        links = dict(self.links.get(tool.key, {}))
        for command in tool.commands:
            directory = tool.scope if tool.source == "script" else tool.scope / "bin"
            executable = directory / command
            links.update(self.app_scripts.get(str(executable), {}))
            try:
                links.update(self.app_scripts.get(str(executable.resolve()), {}))
            except (OSError, RuntimeError):
                pass
        if tool.source == "APT":
            for app in self.apps:
                if app.source=="apt" and app.identifier.split(":")[0]==tool.name.split(":")[0]:
                    links.setdefault("app:apt:"+app.identifier,app.name)
        family = "pip" if tool.source in ("pip","pipx","uv") else tool.source
        lookup = canonical(tool.name) if family == "pip" else tool.name.split(":")[0] if tool.source == "APT" else tool.name
        for consumer in self.dependents.get((tool.source, tool.scope, lookup), ()):
            links.setdefault("tool:" + consumer.key, consumer.name + " · " + source_label(consumer.source))
        for path, groups in self.manifests.items():
            root = Path(path)
            local = (tool.source=="pip" and tool.scope.parent==root and (tool.scope/"pyvenv.cfg").is_file()
                     or tool.project_local and tool.scope == root)
            if local:
                links["project:" + path] = path
            elif (not tool.project_local and not (tool.scope / "pyvenv.cfg").exists()
                  and lookup in groups.get(family, ())):
                links.setdefault("project:" + path, path + " · " + tr("scripts.declared"))
        self.relation_cache[tool.key] = links
        return links

    def selected(self):
        item = self.tree.currentItem()
        return self.tools.get(item.data(0, ROLE)) if item else None

    def render(self, *_):
        if not self.tree.columnCount():
            return
        selected = self.selected()
        self.update_languages()
        self.tree.clear()
        shown = set()
        criterion = self.sort.currentData() or "name"
        descending = self.descending()
        eligible = [t for t in self.tools.values() if self.allows(t)]
        if criterion == "name":
            items = sorted(eligible,key=lambda t:(t.name.casefold(),str(t.scope)),reverse=descending)
        else:
            def sort_key(tool):
                value = tool.size_bytes if criterion == "size" else (tool.modified or None)
                numeric = 0 if value is None else value * (-1 if descending else 1)
                return (value is None,numeric,tool.name.casefold(),str(tool.scope))
            items = sorted(eligible,key=sort_key)
        query = self.search.text().casefold().strip()
        source_filter = self.source_filter.currentData()
        first_match = None
        for tool in items:
            if (source_filter and filter_key(tool.source) != source_filter) or (self.only_updates.isChecked() and tool.key not in self.updates):
                continue
            links = self.relations(tool)
            source = source_label(tool.source)
            if query not in " ".join((tool.name, tool.source, source, str(tool.scope), tool.description, *tool.commands, *links.values())).casefold():
                continue
            shown.add(tool.key)
            item = QTreeWidgetItem(self.tree,
                                   [tool.name + ("  ↑ " + tr("scripts.update") if tool.key in self.updates else ""),
                                    source + " · " + (tool.description or ", ".join(tool.commands) or "—"),
                                    tool.version or "—",
                                    "—" if tool.size_bytes is None else display_size(tool.size_bytes),
                                    datetime.fromtimestamp(tool.modified).strftime("%Y-%m-%d %H:%M") if tool.modified else "—"])
            icon_name = {"APT":"system-software-install","script":"text-x-script"}.get(tool.source,"application-x-executable")
            item.setIcon(0,QIcon.fromTheme(icon_name))
            if tool.key in self.updates:
                green = QColor("#86efac" if self.palette().color(self.backgroundRole()).lightness() < 120 else "#176a37")
                item.setForeground(0,QBrush(green))
            item.setTextAlignment(3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            item.setToolTip(3, tr("scripts.size_unknown") if tool.size_bytes is None else tr("scripts.size_hint"))
            item.setData(0, ROLE, tool.key)
            item.setToolTip(0, f"{source} · {tool.location}")
            item.setToolTip(1,item.text(1))
            if selected and selected.key == tool.key and first_match is None:
                first_match = item
        available=sum(t.key in self.updates for t in eligible)
        self.summary.setText(f"{len(shown)} / {len(eligible)}  ·  ↑ {available}")
        summary_context=tr("scripts.summary",shown=len(shown),total=len(eligible))+"  ·  "+tr("scripts.updates_count",count=available)
        self.summary.setToolTip(summary_context)
        self.summary.setAccessibleName(summary_context)
        self.tree.setCurrentItem(first_match)
        self.selection()

    def selection(self, *_):
        tool = self.selected()
        updating = self.queue_result is not None
        idle = self.job is None and not updating
        self.info_stack.setCurrentWidget(self.update_meter if updating else self.info)
        self.action_stack.setCurrentWidget(self.cancel_update if updating else self.actions_panel)
        self.cancel_update.setEnabled(updating and not self.cancel_requested.is_set())
        ready = tool is not None and idle
        self.remove.setEnabled(ready and self.can_remove(tool))
        self.update.setEnabled(ready and tool.registry and not tool.system)
        self.project.setEnabled(idle)
        self.refresh_state_changed.emit()
        if self.job:
            message = tr(self.job_phase or "scripts.package_action")
        elif tool:
            links = list(self.relations(tool).values())
            source = source_label(tool.source)
            message = f"{source} · {tool.location}"
            if links:
                message += "\n" + tr("scripts.used") + " " + ", ".join(sorted(set(links)))
            uses = [t.name for t in self.tools.values()
                    if t.key != tool.key and ("tool:" + tool.key in self.links.get(t.key, {})
                    or (t.source == tool.source and t.scope == tool.scope and
                        (canonical(t.name) if t.source == "pip" else t.name) in tool.requires))]
            if uses:
                message += "\n" + tr("scripts.uses") + " " + ", ".join(sorted(set(uses)))
            if not tool.registry:
                message += "\n" + tr("scripts.noorigin")
        else:
            message = tr("scripts.hint") if self.tools and self.tree.topLevelItemCount() else tr("scripts.empty")
        if self.registry_state and not self.job:
            message += "\n" + tr(self.registry_state)
        if self.warnings:
            message += "\n" + self.warnings[0]
        if self.last_queue_summary and not updating:
            message=self.last_queue_summary+"\n"+message
        if self.info.toPlainText() != message:
            self.info.setPlainText(message)
            self.info.verticalScrollBar().setValue(0)

    def row_menu(self,pos):
        item = self.tree.itemAt(pos)
        if not item or not item.data(0,ROLE):
            return
        self.tree.setCurrentItem(item)
        tool = self.selected()
        menu = QMenu(self)
        menu.addAction(tr("scripts.details"),lambda: self.details(tool))
        menu.addAction(tr("scripts.graph"),lambda: self.open_graph(tool))
        menu.addAction(tr("scripts.open_origin"),lambda: self.reveal_origin(tool))
        links=menu.addAction(tr("scripts.links"),self.edit_links)
        queue=menu.addAction(tr("scripts.update_queue"),self.choose_update_queue)
        idle=self.job is None and self.queue_result is None
        links.setEnabled(idle)
        queue.setEnabled(idle and any(self.can_update(t) for t in self.tools.values()))
        if self.can_remove(tool):
            menu.addAction(tr("scripts.remove"),lambda:self.act("remove",tool))
        menu.exec(self.tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def details(self,tool):
        if tool is None:
            return
        from core.scanner import App
        update=self.updates.get(tool.key)
        size=display_size(tool.size_bytes) if tool.size_bytes is not None else tr("unknown")
        download=display_size(update.download_bytes) if update and update.download_bytes is not None else ""
        app=App(tool.name,tool.source.lower(),tool.name,"","","",
                version=tool.version,size=size,
                date=datetime.fromtimestamp(tool.modified).strftime("%Y-%m-%d %H:%M") if tool.modified else "",
                has_update=bool(update),new_version=update.version if update else "",update_size=download)
        rows=[(tr("scripts.location"),str(tool.location)),(tr("scripts.license"),tool.license or tr("unknown"))]
        if update:
            delta=update.size_delta
            change=tr("unknown") if delta is None else ("+" if delta>0 else "−" if delta<0 else "")+display_size(abs(delta))
            rows.append((tr("scripts.install_delta"),change))
        icon=QIcon.fromTheme("system-software-install" if tool.source=="APT" else "application-x-executable")
        detail=AppDetailDialog(app,icon,self,source_text=source_label(tool.source),extra_rows=rows,
                               show_launch=False,show_remove=self.can_remove(tool),
                               show_update=self.can_update(tool),description=tool.description)
        detail.resize(550,430)
        detail.remove_requested.connect(lambda:self._choose_detail_action(detail,"remove",tool))
        detail.update_requested.connect(lambda:self._choose_detail_action(detail,"update",tool))
        extra=QHBoxLayout()
        extra.setSpacing(8)
        graph=QPushButton(tr("scripts.graph"))
        graph.clicked.connect(lambda:self.open_graph(tool))
        extra.addWidget(graph)
        reveal=QPushButton(tr("scripts.open_origin"))
        reveal.clicked.connect(lambda:self.reveal_origin(tool,reveal))
        extra.addWidget(reveal)
        try:
            url=urlsplit(tool.website)
        except ValueError:
            url=None
        if url and url.scheme in ("https","http") and url.hostname and not url.username:
            website=QPushButton(tr("scripts.website"))
            website.setToolTip(tool.website)
            website.clicked.connect(lambda:QDesktopServices.openUrl(QUrl(tool.website)))
            extra.addWidget(website)
        extra.addStretch()
        detail.content_layout.insertLayout(detail.content_layout.count()-1,extra)
        if update and tool.source=="APT" and self.can_update(tool):
            from core.operation_plan import plan_package_operation
            from shiboken6 import isValid
            status=QLabel(tr("plan.building"))
            status.setWordWrap(True)
            status.setTextFormat(Qt.TextFormat.PlainText)
            detail.content_layout.insertWidget(detail.content_layout.count()-2,status)
            job=ScriptJob(lambda:plan_package_operation("apt","update",tool.name),self)
            self.detail_jobs.add(job)

            def plan_done():
                self.detail_jobs.discard(job)
                if isValid(detail) and detail.isVisible():
                    plan=job.result
                    if job.error or not plan or plan.error:
                        status.setText(tr("plan.failed",error=job.error or getattr(plan,"error", "")))
                    else:
                        status.setText(tr("scripts.apt_plan",count=sum(x.startswith("Inst ") for x in plan.summary.splitlines())))
                job.deleteLater()

            job.finished.connect(plan_done)
            job.start()
        detail.exec()
        detail.deleteLater()

    def _choose_detail_action(self,dialog,action,tool):
        dialog.accept()
        self.act(action,tool)

    def reveal_origin(self,tool,button=None):
        from core.script_update import origin_path
        from shiboken6 import isValid
        if button is not None:
            button.setEnabled(False)

        def reveal():
            path=origin_path(tool)
            sent=False
            if path is not None and path.is_file() and shutil.which("gdbus"):
                try:
                    uri=json.dumps([path.as_uri()],ensure_ascii=False)
                    result=subprocess.run(["gdbus","call","--session","--timeout","2",
                        "--dest","org.freedesktop.FileManager1","--object-path","/org/freedesktop/FileManager1",
                        "--method","org.freedesktop.FileManager1.ShowItems",uri,"''"],
                        capture_output=True,timeout=3)
                    sent=result.returncode==0
                except (OSError,ValueError,subprocess.SubprocessError):
                    pass
            return path,sent

        job=ScriptJob(reveal,self)
        self.detail_jobs.add(job)

        def ready():
            self.detail_jobs.discard(job)
            job.deleteLater()
            if button is not None and isValid(button):
                button.setEnabled(True)
            path,sent=job.result if job.result else (None,False)
            if self.window._close_pending or sent:
                return
            if path is None:
                self.window._status_bar.showMessage(tr("scripts.origin_missing"),7000)
                return
            folder=path if path.is_dir() else path.parent
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                self.window._status_bar.showMessage(str(folder),10000)

        job.finished.connect(ready)
        job.start()

    def graph_data(self):
        nodes = {}
        edges = {}
        tools = [t for t in self.tools.values() if self.allows(t)]
        for tool in tools:
            nodes["tool:"+tool.key] = (tool.name,"package",tool.key in self.updates,str(tool.location))
        for tool in tools:
            start = "tool:"+tool.key
            if tool.source == "pip" and (tool.scope / "pyvenv.cfg").is_file():
                key = "virtualenv:" + str(tool.scope)
                nodes[key] = (tool.scope.name,"virtualenv",False,str(tool.scope))
                edges[start,key] = (tr("scripts.environment"),str(tool.scope/"pyvenv.cfg"))
            for key,label in self.relations(tool).items():
                kind,_,ident = key.partition(":")
                if kind == "tool":
                    if key not in nodes:
                        continue
                    prior = key in self.links.get(tool.key,{})
                    consumer = self.tools.get(ident)
                    record = str(consumer.location) if consumer else ""
                    edges[start,key] = (tr("scripts.manual_link") if prior else tr("scripts.required_by"),record if not prior else "")
                    continue
                if kind not in ("project","app"):
                    continue
                record = ""
                manual = key in self.links.get(tool.key,{})
                if kind == "project":
                    facts = self.manifests.get(ident,{})
                    family = "pip" if tool.source in ("pip","pipx","uv") else tool.source
                    name = canonical(tool.name) if family == "pip" else tool.name
                    record = ", ".join(sorted(facts.get("@"+family+":"+name,())))
                    if not record and tool.source=="pip" and tool.scope.parent==Path(ident) and (tool.scope/"pyvenv.cfg").is_file():
                        record = str(tool.scope/"pyvenv.cfg")
                    elif not record and tool.project_local:
                        record = str(Path(ident)/"package.json")
                else:
                    record = next((a.desktop_path for a in self.apps if f"{a.source}:{a.identifier}" == ident),"")
                nodes[key] = (label,kind,False,ident if kind == "project" else record)
                edges[start,key] = (tr("scripts.manual_link") if manual else tr("scripts.detected_link"),record)
        return nodes, [(a,b,kind,path) for (a,b),(kind,path) in edges.items()]

    def open_graph(self,tool):
        nodes,edges = self.graph_data()
        key = "tool:"+tool.key
        if key in nodes:
            dialog = ScriptGraph(self,key,nodes,edges)
            dialog.exec()
            dialog.deleteLater()

    def edit_links(self):
        tool = self.selected()
        if not tool:
            return
        current = self.links.get(tool.key, {})
        targets = dict(current)
        targets.update({"project:" + path: path for path in self.projects})
        targets.update({"app:" + a.source + ":" + a.identifier: a.name for a in self.apps})
        targets.update({"tool:" + t.key: f"{t.name} ({t.source} · {t.scope})"
                        for t in self.tools.values() if t.key != tool.key and self.allows(t)})
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("scripts.links") + " · " + tool.name)
        dialog.resize(530, 420)
        layout = QVBoxLayout(dialog)
        search = QLineEdit()
        search.setPlaceholderText(tr("scripts.search"))
        search.setClearButtonEnabled(True)
        layout.addWidget(search)
        choices = QListWidget()
        layout.addWidget(choices)
        def filter_targets(text):
            for index in range(choices.count()):
                item = choices.item(index)
                item.setHidden(text.casefold() not in item.text().casefold())
        search.textChanged.connect(filter_targets)
        for key, label in sorted(targets.items(), key=lambda kv: kv[1].casefold()):
            kind = {"app": "application", "tool": "package", "project": "projectname"}[key.split(":", 1)[0]]
            item = QListWidgetItem(f"{tr('scripts.' + kind)} · {label}", choices)
            item.setData(ROLE, key)
            item.setCheckState(Qt.CheckState.Checked if key in current else Qt.CheckState.Unchecked)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(buttons)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec():
            self.links[tool.key] = {item.data(ROLE): targets[item.data(ROLE)] for i in range(choices.count())
                                    if (item := choices.item(i)).checkState() == Qt.CheckState.Checked}
            self.settings.setValue("scripts/links", json.dumps(self.links, ensure_ascii=False))
            self.relation_cache.pop(tool.key,None)
            self.render()
        dialog.deleteLater()

    def can_update(self, tool):
        return not tool.system and tool.registry and self.allows(tool)

    def choose_update_queue(self):
        if self.job or self.queue_result is not None or self.window._operation_busy():
            return
        source=self.source_filter.currentData()
        tools=sorted((t for t in self.tools.values()
                      if self.can_update(t) and (not source or source==filter_key(t.source))
                      and (not self.only_updates.isChecked() or t.key in self.updates)),
                     key=lambda t:(t.name.casefold(),t.source,str(t.scope)))
        if not tools:
            return
        dialog=QDialog(self)
        dialog.setWindowTitle(tr("scripts.update_queue"))
        dialog.resize(560,420)
        layout=QVBoxLayout(dialog)
        details=QLabel(tr("scripts.queue_rule"))
        details.setWordWrap(True)
        layout.addWidget(details)
        choices=QListWidget()
        layout.addWidget(choices)
        current=self.selected()
        for tool in tools:
            row=QListWidgetItem(f"{tool.name} · {source_label(tool.source)} · {tool.scope}",choices)
            row.setCheckState(Qt.CheckState.Checked if tool.key in self.updates or tool==current else Qt.CheckState.Unchecked)
        def chosen():
            return [t for i,t in enumerate(tools) if choices.item(i).checkState()==Qt.CheckState.Checked]
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        go=buttons.addButton(tr("queue.start"),QDialogButtonBox.ButtonRole.AcceptRole)
        go.setEnabled(bool(chosen()))
        choices.itemChanged.connect(lambda:go.setEnabled(bool(chosen())))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        result=chosen() if dialog.exec() else []
        dialog.deleteLater()
        if result:
            self.start_queue(result)

    def start_queue(self,tools):
        if self.job or self.queue_result is not None:
            return
        unique={t.key:t for t in tools if self.can_update(t)}
        if not unique:
            return
        self.cancel_requested.clear()
        self.update_queue=list(unique.values())
        self.last_queue_summary=""
        self.last_update_label=""
        self.queue_result=dict(updated=0,failed=0,skipped=0,unchanged=0)
        self.mutating=True
        self.selection()
        self.advance_queue()

    def cancel_queue(self):
        if self.queue_result is None or self.cancel_requested.is_set():
            return
        self.cancel_requested.set()
        self.queue_result["skipped"]+=len(self.update_queue)
        self.update_queue.clear()
        self.cancel_update.setEnabled(False)
        self.update_meter.set_cancelling()
        self.window._status_bar.showMessage(tr("scripts.cancel_pending"),10000)

    def advance_queue(self):
        if self.queue_result is None:
            return
        if self.window._close_pending:
            self.update_queue.clear()
        if not self.update_queue:
            counts=self.queue_result
            self.queue_result=None
            self.cancel_requested.clear()
            self.mutating=False
            summary=tr("scripts.verified_result",**counts)
            self.last_queue_summary=summary+"  ·  "+self.last_update_label if self.last_update_label else summary
            self.selection()
            self.window._status_bar.showMessage(summary,15000)
            if not self.window._close_pending:
                self.reload()
            return
        tool=self.update_queue.pop(0)
        if not self.can_update(tool):
            self.queue_result["skipped"]+=1
            QTimer.singleShot(0,self.advance_queue)
            return
        self.update_meter.start(tool.name)
        if self.isVisible():
            FadeAnimator.fade_in(self.update_meter,duration_ms=160)
        replacement=None
        title=tr("scripts.update")
        origin=source_label(tool.source)
        if tool.source=="script":
            replacement,_=QFileDialog.getOpenFileName(self,tr("scripts.replace"))
            if not replacement:
                self.queue_result["skipped"]+=1
                self.update_meter.hide()
                QTimer.singleShot(0,self.advance_queue)
                return
        body=f"{tool.name} · {origin}\n{tool.scope}\n{tool.location}"
        body += "\n\n" + tr("scripts.scope")
        if tool.project_local:
            body += "\n" + tr("scripts.manifest")
        if replacement:
            body += "\n← " + replacement
        def complete(job):
            outcome,detail,*warnings=("failed",job.error) if job.error else job.result
            ok=outcome!="failed"
            self.update_meter.finish(ok,detail,outcome=outcome)
            self.last_update_label=self.update_meter.title.text()
            self.queue_result[outcome]+=1
            head=f"{origin} · {tool.name}"
            if outcome=="failed":
                self.window._add_error(tr("update.error_log",name=tool.name,source=origin)+"\n"+detail)
            else:
                from core.logger import get_logger
                get_logger().info("%s: %s %s",head,outcome,detail)
                if outcome=="updated" and self.isVisible():
                    self.success_flash.flash()
                for warning in warnings:
                    if warning:
                        self.window._add_error(tr("queue.partial",name=tool.name)+"\n"+warning)
            QTimer.singleShot(0,self.advance_queue)

        def approve(plan=None):
            description=body + (tr("plan.summary",summary=plan.summary) if plan else "")
            if self.window._close_pending or self.cancel_requested.is_set() or not self.window._confirm_action(title,description,title):
                self.queue_result["skipped"]+=1
                self.update_meter.hide()
                QTimer.singleShot(0,self.advance_queue)
                return

            self.update_meter.record("prepare",None)
            self.window._status_bar.showMessage(f"{origin} · {tool.name} · {tr('scripts.working')}")
            def perform(report):
                if plan:
                    from core.operation_plan import plan_package_operation
                    from core.update_progress import apt_installed_version, apt_update
                    live=next((t for t in apt_inventory(headless_only=True) if t.key==tool.key),None)
                    if live is None or live.system or live.version!=tool.version:
                        return "failed",tr("plan.changed")
                    current=plan_package_operation("apt","update",tool.name)
                    if current.error or current.fingerprint!=plan.fingerprint:
                        return "failed",current.error or tr("plan.changed")
                    if self.cancel_requested.is_set():
                        return "skipped",""
                    report("download",None)
                    result=apt_update(tool.name,report)
                    report("verify",None)
                    after=apt_installed_version(tool.name)
                    if not result or not after:
                        return "failed",tr("scripts.verify_failed")
                    if after==tool.version:
                        return "unchanged",after
                    return "updated",f"{tool.version} → {after}",getattr(result,"detail","")
                from core.script_update import verify_installed_update
                if self.cancel_requested.is_set():
                    return "skipped",""
                return verify_installed_update(tool,report,replacement,cancelled=self.cancel_requested.is_set)
            self.start(perform,complete,reports=True)

        if tool.source=="APT":
            self.update_meter.record("prepare",None)
            from core.operation_plan import plan_package_operation
            def planned(job):
                if self.cancel_requested.is_set():
                    self.queue_result["skipped"]+=1
                    QTimer.singleShot(0,self.advance_queue)
                    return
                plan=job.result
                if job.error or not plan or plan.error:
                    failure=job.error or getattr(plan,"error","") or tr("plan.changed")
                    self.update_meter.finish(False,failure)
                    self.last_update_label=self.update_meter.title.text()
                    self.window._add_error(tr("update.error_log",name=tool.name,source=origin)+"\n"+failure)
                    self.queue_result["failed"]+=1
                    QTimer.singleShot(0,self.advance_queue)
                else:
                    approve(plan)
            self.start(lambda:plan_package_operation("apt","update",tool.name),planned)
        else:
            approve()

    def can_remove(self,tool):
        return not tool.system and self.allows(tool)

    def act(self, action, tool=None):
        tool = tool or self.selected()
        if not tool or tool.system or self.job or self.queue_result is not None or self.window._operation_busy():
            return
        if action=="update":
            self.start_queue([tool])
        elif action=="remove" and self.can_remove(tool):
            self.remove_installed(tool)

    def remove_installed(self,tool):
        from core.script_remove import verify_apt_purge, verify_user_remove
        from core.operation_plan import plan_package_operation

        title=tr("scripts.remove")
        scope=source_label(tool.source)
        details=f"{tool.name} · {tool.version or '—'} · {scope}\n{tool.location}"
        linked=sorted(set(self.relations(tool).values()))
        if linked:
            details+="\n\n"+tr("scripts.used")+" "+", ".join(linked[:12])
            if len(linked)>12:
                details+=f" (+{len(linked)-12})"
        details+="\n\n"+tr("scripts.remove_boundary")
        if tool.source=="APT":
            details+="\n"+tr("scripts.purge_scope")
        elif tool.project_local:
            details+="\n"+tr("scripts.manifest")
        elif tool.source in ("pipx","uv"):
            details+="\n"+tr("scripts.remove_environment")

        def finished(job):
            ok,detail = (False,job.error) if job.error else job.result
            if ok:
                self.links.pop(tool.key,None)
                for links in self.links.values():
                    links.pop("tool:"+tool.key,None)
                self.settings.setValue("scripts/links",json.dumps(self.links,ensure_ascii=False))
                self.tools.pop(tool.key,None)
                self.updates.pop(tool.key,None)
                self.relation_cache.clear()
                self.render()
                self.window._status_bar.showMessage(tr("scripts.remove_verified",name=tool.name),8000)
            else:
                message=tr("scripts.remove_failed",name=tool.name,detail=detail)
                self.window._add_error(message)
                if not self.window._close_pending:
                    QMessageBox.warning(self,title,message[-4000:])
            self.check_requested=True
            self.dirty=True

        def approve(plan=None):
            review=details+(tr("plan.summary",summary=plan.summary) if plan else "")
            if self.window._close_pending or not self.window._confirm_action(title,review,title):
                return
            self.mutating=True
            self.start((lambda:verify_apt_purge(tool,plan)) if plan else (lambda:verify_user_remove(tool)),finished)

        if tool.source=="APT":
            def planned(job):
                plan=job.result
                if job.error or not plan or plan.error:
                    failure=job.error or getattr(plan,"error","") or tr("plan.changed")
                    message=tr("scripts.remove_failed",name=tool.name,detail=failure)
                    self.window._add_error(message)
                    if not self.window._close_pending:
                        QMessageBox.warning(self,title,message)
                    return
                approve(plan)
            self.mutating=True
            self.start(lambda:plan_package_operation("apt","purge",tool.name),planned)
        else:
            approve()
