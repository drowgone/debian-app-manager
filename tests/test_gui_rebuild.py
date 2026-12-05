import os
import time
import zipfile
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QDialog, QListWidget, QMessageBox

from core.scanner import App
from gui.main_window import MainWindow


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    app = QApplication.instance() or QApplication([])
    from PySide6.QtCore import QSettings
    settings=QSettings(str(tmp_path/"scripts.ini"),QSettings.Format.IniFormat)
    with patch.object(QTimer, "singleShot"), patch("gui.scripts_tab.QSettings",return_value=settings):
        w = MainWindow()
    with patch.object(w._disk_timer, "start"):
        yield w
    w.close()
    app.processEvents()


def wait_for(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(.01)
    assert predicate()


def test_navigation_search_updates_and_cleaning(window):
    w = window
    assert not any(box.isChecked() for box in (w._chk_apt_cache, w._chk_apt_autoremove,
                   w._chk_apt_leftovers, w._chk_flatpak, w._chk_journal))
    w.show()
    w.resize(1100, 720)
    assert w._navigation.isVisible()
    w._navigation.setCurrentRow(w._TAB_CLEANER)
    assert w._tabs.currentIndex() == w._TAB_CLEANER
    w.resize(800, 600)
    assert w._tabs.tabBar().isVisible() and not w._navigation.isVisible()
    a, b = [App(name, source, "same", "", "", "") for name, source in
            (("One", "apt"), ("Two", "snap"))]
    w._on_apps_ready([a, b])
    w._on_updates_ready({("snap", "same"): "2"})
    assert not a.has_update and b.has_update and b.new_version == "2"
    w._focus_search()
    w._search_input.setText("absent")
    w._filter_apps()
    assert w._empty_apps.isVisible()
    w._search_input.setText("same")
    w._filter_apps()
    assert w._apps_table.rowCount() == 2 and not w._empty_apps.isVisible()
    w._clean_results = [(True, "ok"), (False, "bad")]
    with patch.object(QMessageBox, "warning") as warned, patch.object(QMessageBox, "information") as informed:
        w._on_clean_finished_all()
    assert warned.called and not informed.called


def test_file_review_guards(window, tmp_path):
    image = tmp_path / "x.AppImage"
    image.write_bytes(b"unchanged")
    with patch("core.appimage_manager.APPIMAGE_DIR", str(tmp_path)), patch.object(QMessageBox, "warning"):
        window._handle_dropped_file(str(image))
    assert image.read_bytes() == b"unchanged" and window._install_worker is None
    deb = tmp_path / "y.deb"
    deb.touch()
    with patch.object(window, "_confirm_action", return_value=False):
        window._handle_dropped_file(str(deb))
    assert window._install_worker is None
    bad = tmp_path / "bad.zip"
    bad.touch()
    with patch.object(QMessageBox, "warning") as warning:
        window._handle_dropped_file(str(bad))
        wait_for(lambda: not window._planning)
    assert warning.called and window._archive_stage is None


def test_archive_installs_only_selected_snapshot(window, tmp_path):
    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("one.deb", b"one")
        archive.writestr("two.deb", b"two")

    def choose(dialog):
        dialog.findChild(QListWidget).item(0).setCheckState(Qt.CheckState.Unchecked)
        return QDialog.DialogCode.Accepted

    def install(paths, **kwargs):
        assert len(paths) == 1 and paths[0].endswith("/two.deb")
        with open(paths[0], "rb") as package:
            assert package.read() == b"two"
        return True, "ok"

    with patch.object(QDialog, "exec", choose), patch.object(window, "_start_scan"), \
         patch("core.installer._install_deb_files", side_effect=install) as adapter:
        window._handle_dropped_file(str(path))
        wait_for(lambda: window._archive_stage is None)
    assert adapter.call_count == 1


def test_update_worker_delivers_source_qualified_keys(window):
    from core.updater import UpdateResult
    w = window
    apps = [App(source, source, "same", "", "", "") for source in ("apt", "snap")]
    w._on_apps_ready(apps)
    with patch("gui.scan_worker.check_snap_updates", return_value=UpdateResult("snap", "ok", {"same": "2"})), \
         patch("gui.scan_worker.check_apt_updates", return_value=UpdateResult("apt", "ok")), \
         patch("gui.scan_worker.check_flatpak_updates", return_value=UpdateResult("flatpak", "unavailable")):
        w._start_update_check()
        wait_for(lambda: apps[1].has_update)
    assert not apps[0].has_update and apps[1].new_version == "2"
    assert "flatpak" in w._missing_sources and not w._errors


def test_update_plan_recheck_and_execute(window):
    from core.operation_plan import PackagePlan
    from PySide6.QtCore import QThread
    w = window
    package = App("Example", "apt", "demo", "", "", "")
    w._on_apps_ready([package])
    w._on_updates_ready({("apt", "demo"): "2"})
    w._updates_only.setChecked(True)
    assert w._apps_table.rowCount() == 1
    plan = PackagePlan("apt", "update", "demo", "upgrade demo", True, "same")
    with patch("core.operation_plan.plan_package_operation", return_value=plan) as preview, \
         patch.object(w, "_confirm_action", return_value=True) as approve, \
         patch("gui.main_window.update_apt_package", return_value=True) as update, \
         patch.object(w, "_start_scan") as refresh:
        w._on_update_app(package)
        wait_for(lambda: refresh.called)
    assert preview.call_count == 2 and approve.call_count == 1
    update.assert_called_once()
    assert update.call_args.args[0] == "demo" and callable(update.call_args.args[1])
    assert not package.has_update and w._apps_table.rowCount() == 0


def test_close_waits_for_worker_without_blocking_ui(window):
    from PySide6.QtCore import QThread
    w = window
    w.show()
    class SlowWorker(QThread):
        def run(self):
            self.msleep(300)
    worker = SlowWorker(w)
    worker.start()
    assert not w.close()
    assert w.isVisible()
    wait_for(lambda: not w.isVisible())
    assert not worker.isRunning()


@pytest.mark.parametrize("phase,expected", [("download", [43, 0]), ("install", [100, 43])])
def test_failed_update_freezes_both_views(window, phase, expected):
    from gui.app_detail_dialog import AppDetailDialog
    from PySide6.QtGui import QIcon
    w = window
    app = App("Example", "apt", "demo", "", "", "")
    w._on_apps_ready([app])
    w._on_updates_ready({("apt", "demo"): ("2", "3 MiB")})
    dialog = AppDetailDialog(app, QIcon(), w)
    def fail(identifier, report):
        if phase == "install":
            report("download", 100)
        report(phase, 43)
        raise RuntimeError("backend failure")
    with patch("gui.main_window.update_apt_package", fail):
        w._execute_update(app, dialog)
        wait_for(lambda: w._update_meter.failed)
    w._populate_apps_table()
    for meter in (dialog.update_meter, w._update_meter):
        meter.record(phase, 89)
        assert [bar.value() for bar in meter.bars.values()] == expected
        assert "#b52239" in meter.bars[phase].styleSheet()
    assert app.update_size == "3 MiB"
    assert "backend failure" in w._errors[-1]


def test_scripts_multilink_persistence_and_flat_list(window, tmp_path):
    from core.scripts import Tool
    from gui.scripts_tab import ScriptsTab
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QListWidget
    tab = window._scripts
    tab.settings = QSettings(str(tmp_path / "test.ini"), QSettings.Format.IniFormat)
    project = str(tmp_path / "example")
    tab.projects = [project]
    tab.apps = [App("Editor", "apt", "editor", "", "", "")]
    item = Tool("pip", "formatter", "1", tmp_path / "installed", tmp_path, ("fmt",), (), 1000)
    tab.tools = {item.key: item}
    tab.render()
    tab.tree.setCurrentItem(tab.tree.topLevelItem(0))

    def link_both(dialog):
        choices = dialog.findChild(QListWidget)
        assert choices.count() == 2
        for i in range(choices.count()):
            choices.item(i).setCheckState(Qt.CheckState.Checked)
        return QDialog.DialogCode.Accepted

    with patch.object(QDialog, "exec", link_both):
        tab.edit_links()
    assert set(tab.relations(item).values()) == {project, "Editor"}
    assert tab.tree.topLevelItemCount() == 1
    with patch("gui.scripts_tab.QSettings", return_value=tab.settings):
        restored = ScriptsTab(window)
    assert restored.links[item.key] == tab.links[item.key]
    tab.search.setText("Editor")
    assert tab.tree.topLevelItemCount() == 1
    with patch.object(tab, "refresh"):
        tab.forget_project(project)
    assert tab.links[item.key] == {"app:apt:editor": "Editor"}


def test_copy_errors_selection_and_all(window):
    w = window
    w._add_error("first\nsecond line")
    w._add_error("second entry")
    w._copy_errors_btn.click()
    assert QApplication.clipboard().text() == "\n".join(w._errors)
    w._errors_list.item(0).setSelected(True)
    w._copy_errors_btn.click()
    assert QApplication.clipboard().text() == w._errors[0]
    w._copy_all_errors_btn.click()
    assert QApplication.clipboard().text() == "\n".join(w._errors)
    assert w._errors_list.item(0).isSelected()
    w._clear_errors()
    assert not w._copy_errors_btn.isEnabled()
    assert not w._copy_all_errors_btn.isEnabled()


def test_scripts_combines_language_sort_and_relationship_filters(window, tmp_path):
    from core.scripts import Tool
    from types import SimpleNamespace

    tab = window._scripts
    project = str(tmp_path / "demo")
    tab.projects = [project]
    shared = Tool("pip", "shared", "1", tmp_path / "shared", tmp_path, ("shared",), (), 1000)
    parent = Tool("pip", "parent", "2", tmp_path / "parent", tmp_path, (), ("shared",), 2000)
    npm = Tool("npm", "utility", "3", tmp_path / "utility", tmp_path, ("util",), (), 3000)
    tab.links = {shared.key: {"project:" + project: project, "app:flatpak:app": "Example"}}
    tab.loaded(SimpleNamespace(error="", result=([shared, parent, npm], {project: {"pip": {"shared"}}}, [])))
    tab.only_updates.setChecked(False)
    tab.source_filter.setCurrentIndex(tab.source_filter.findData("python"))
    assert tab.tree.topLevelItemCount() == 2
    tab.sort.setCurrentIndex(1)
    assert tab.tree.topLevelItem(0).text(0) == "parent"
    links = tab.relations(shared)
    assert links["project:" + project] == project
    assert links["app:flatpak:app"] == "Example"
    assert links["tool:" + parent.key] == "parent · Python · pip"
    tab.search.setText("Example")
    assert tab.tree.topLevelItemCount() == 1
    assert tab.tree.topLevelItem(0).text(0) == "shared"


def test_scripts_size_sort_is_numeric_and_unknown_always_last(window, tmp_path):
    from core.scripts import Tool
    tab = window._scripts
    values = [Tool("pip", name, "1", tmp_path / name, tmp_path, (), (), 1000, size_bytes=size)
              for name, size in (("missing", None), ("medium", 1024), ("tiny", 30), ("largest", 3000), ("zero", 0))]
    tab.tools = {t.key: t for t in values}
    tab.sort.setCurrentIndex(2)
    rows = lambda: [tab.tree.topLevelItem(i).text(0) for i in range(tab.tree.topLevelItemCount())]
    assert rows() == ["largest", "medium", "tiny", "zero", "missing"]
    tab.sort_reverse.click()
    assert rows() == ["zero", "tiny", "medium", "largest", "missing"]
    assert tab.tree.topLevelItem(4).text(3) == "—"
    assert tab.tree.topLevelItem(2).text(3) == "1.0 KiB"


def test_update_queue_continues_after_package_error_and_plan_error(window):
    from core.operation_plan import PackagePlan
    from unittest.mock import Mock
    w = window
    batch = [App(name, source, ident, "", "", "") for name, source, ident in (
        ("Failed", "apt", "broken"), ("Blocked", "apt", "blocked"), ("Good", "flatpak", "org.demo.Good"))]
    for app in batch:
        app.has_update = True
    w._apps = batch

    def plan(source, action, ident):
        return PackagePlan(source, action, ident, "details", True, ident,
                           "APT blocked" if ident == "blocked" else "")

    failed = Mock(side_effect=RuntimeError("broken postinst"))
    succeeds = Mock(return_value=True)
    with patch("core.operation_plan.plan_package_operation", side_effect=plan), \
         patch.object(w, "_confirm_action", return_value=True) as consent, \
         patch("gui.main_window.update_apt_package", failed), \
         patch("gui.main_window.update_flatpak_app", succeeds), \
         patch.object(w, "_start_scan") as refresh:
        w._start_update_queue(batch)
        wait_for(lambda: w._queue_results is None)
    assert consent.call_count == 2
    assert failed.call_args.args[0] == "broken"
    assert succeeds.call_args.args[0] == "org.demo.Good"
    assert batch[0].has_update and batch[1].has_update and not batch[2].has_update
    assert any("broken postinst" in error for error in w._errors)
    assert any("APT blocked" in error for error in w._errors)
    refresh.assert_called_once()


def test_script_graph_recenter_size_and_update_filter(window,tmp_path):
    from types import SimpleNamespace
    from core.scripts import Tool
    from core.scripts_catalog import UpdateInfo
    from gui.script_graph import ScriptGraph
    tab=window._scripts
    project=str(tmp_path/"site")
    consumer=Tool("pip","cli","1",tmp_path/"cli",tmp_path,(),("helper",),0)
    helper=Tool("pip","helper","1",tmp_path/"helper",tmp_path,(),(),0)
    system=Tool("APT","systemd","1",tmp_path/"systemd",tmp_path,(),(),0,system=True)
    manifest_path=project+"/requirements.txt"
    tab.loaded(SimpleNamespace(error="",result=([consumer,helper,system],
        {project:{"pip":{"helper"},"@pip:helper":{manifest_path}}},[],
        {helper.key:UpdateInfo("2")})))
    tab.only_updates.setChecked(True)
    assert tab.tree.topLevelItemCount()==1
    assert "↑" in tab.tree.topLevelItem(0).text(0)
    nodes,edges=tab.graph_data()
    key="tool:"+helper.key
    assert nodes[key][2]
    assert any(e[0]==key and e[1]=="project:"+project and e[3]==manifest_path for e in edges)
    graph=ScriptGraph(tab,key,nodes,edges)
    graph.show()
    QApplication.processEvents()
    assert len(graph.scene.items())>=3
    graph.recenter("tool:"+consumer.key)
    assert graph.root=="tool:"+consumer.key
    graph.close()


def test_graph_zoom_wheel_buttons_and_fit(window):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent
    from gui.script_graph import ScriptGraph
    nodes = {str(i):(f"Node {i}","package",False,"") for i in range(35)}
    edges = [("0",str(i),"relation","") for i in range(1,35)]
    dialog = ScriptGraph(window,"0",nodes,edges)
    dialog.show()
    QApplication.processEvents()
    view = dialog.view
    fit = view.transform().m11()
    dialog.zoom_in.click()
    assert view.transform().m11() > fit
    dialog.zoom_out.click()
    assert abs(view.transform().m11()-fit)<.00001
    wheel = QWheelEvent(QPointF(250,150),QPointF(250,150),QPoint(),QPoint(0,120),
                        Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
    QApplication.sendEvent(view.viewport(),wheel)
    assert view.transform().m11() > fit and wheel.isAccepted()
    view.zoom_by(4)
    bar = view.verticalScrollBar()
    bar.setValue((bar.maximum()+bar.minimum())//2)
    start = bar.value()
    trackpad = QWheelEvent(QPointF(250,150),QPointF(250,150),QPoint(0,-30),QPoint(),
                           Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.ScrollUpdate,False)
    QApplication.sendEvent(view.viewport(),trackpad)
    assert bar.value() > start
    dialog.zoom_fit.click()
    assert abs(view.transform().m11()-fit)<.01 and "%" in dialog.zoom_readout.text()
    dialog.close()


def test_tools_list_ctrl_wheel_zooms_but_plain_wheel_scrolls(window):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QTreeWidgetItem
    tab = window._scripts
    tree=tab.tree
    with patch.object(tab,"refresh"):
        window.resize(840,520)
        window._tabs.setCurrentWidget(tab)
        window.show()
        QApplication.processEvents()
    for i in range(100):
        QTreeWidgetItem(tree,[f"Row {i:02}"])
    QApplication.processEvents()
    def wheel(delta, modifier=Qt.KeyboardModifier.NoModifier):
        event = QWheelEvent(QPointF(50,50),QPointF(50,50),QPoint(),QPoint(0,delta),
                            Qt.MouseButton.NoButton,modifier,Qt.ScrollPhase.NoScrollPhase,False)
        QApplication.sendEvent(tree.viewport(),event)
    ctrl=Qt.KeyboardModifier.ControlModifier
    initial=tree.font().pointSizeF()
    wheel(120,ctrl)
    enlarged=tree.font().pointSizeF()
    assert tree.zoom_step==1 and enlarged>initial
    assert tab.settings.value("scripts/list_zoom",type=int)==1
    wheel(-120)
    assert tree.verticalScrollBar().value()>0 and tree.font().pointSizeF()==enlarged
    wheel(-120,ctrl)
    assert tree.zoom_step==0 and abs(tree.font().pointSizeF()-initial)<.01


def test_script_queue_failure_does_not_cancel_next_manager_and_keeps_progress(window,tmp_path):
    from core.scripts import Tool
    from unittest.mock import call
    tab=window._scripts
    one=Tool("pip","bad","1",tmp_path/"one",tmp_path,(),(),0)
    two=Tool("npm","good","1",tmp_path/"two",tmp_path,(),(),0)
    tab.tools={t.key:t for t in (one,two)}
    events=[]
    def mock_operate(tool,report,replacement,*,cancelled):
        events.append(tool.source)
        report("download",42)
        if tool==one:
            return "failed","fixture error"
        report("download",100)
        report("install",60)
        return "updated","1 → 2"
    with patch("gui.scripts_tab.scan",return_value=([one,two],[])), \
         patch.object(window,"_confirm_action",return_value=True), \
         patch("core.script_update.verify_installed_update",mock_operate), \
         patch.object(tab,"reload"):
        tab.start_queue([one,one,two])
        wait_for(lambda:tab.queue_result is None)
    assert events==["pip","npm"]
    assert "fixture error" in window._errors[-1]
    assert tab.update_meter.done
    assert all(bar.value()==100 for bar in tab.update_meter.bars.values())


def test_origin_button_opens_parent_if_no_file_manager_selector(window,tmp_path):
    from core.scripts import Tool
    file=tmp_path/"script.sh";file.touch()
    tool=Tool("script","script.sh","",file,tmp_path,(),(),0)
    tab=window._scripts
    with patch("gui.scripts_tab.QDesktopServices.openUrl",return_value=True) as opener, \
         patch("gui.scripts_tab.shutil.which",return_value=None):
        tab.reveal_origin(tool)
        wait_for(lambda:opener.called)
    assert opener.call_args.args[0].toLocalFile()==str(tmp_path)


def test_simplified_scripts_sort_restores_previous_direction(window,tmp_path):
    from PySide6.QtCore import QSettings
    from gui.scripts_tab import ScriptsTab
    settings=QSettings(str(tmp_path/"sort.ini"),QSettings.Format.IniFormat)
    settings.setValue("scripts/sort",3)
    with patch("gui.scripts_tab.QSettings",return_value=settings):
        tab=ScriptsTab(window)
        assert [tab.sort.itemData(i) for i in range(tab.sort.count())]==["name","date","size"]
        assert tab.sort.currentData()=="size" and not tab.descending()
        tab.sort_reverse.click()
        reloaded=ScriptsTab(window)
        assert reloaded.sort.currentData()=="size" and reloaded.descending()
        reloaded.sort.setCurrentIndex(reloaded.sort.findData("name"))
        assert not reloaded.descending()

def test_scripts_language_menu_offers_apt_without_showing_system_packages(window,tmp_path):
    from core.scripts import Tool
    tab=window._scripts
    found=[Tool(src,name,"1",tmp_path/name,tmp_path,(),(),0)
           for src,name in (("pip","one"),("pipx","two"),("uv","three"),("Cargo","rust"),("APT","apt"))]
    found.append(Tool("APT","system","1",tmp_path/"system",tmp_path,(),(),0,system=True))
    tab.tools={t.key:t for t in found}
    tab.render()
    from PySide6.QtWidgets import QComboBox
    assert set(tab.findChildren(QComboBox))=={tab.source_filter,tab.sort}
    assert not tab.tree.rootIsDecorated()
    assert [tab.source_filter.itemData(i) for i in range(tab.source_filter.count())]==["","apt","python","rust"]
    tab.only_updates.setChecked(False)
    tab.source_filter.setCurrentIndex(tab.source_filter.findData("apt"))
    assert tab.source_filter.currentText()=="APT · Debian"
    assert tab.tree.topLevelItemCount()==1
    assert tab.tree.topLevelItem(0).text(0)=="apt"
    assert tab.settings.value("scripts/language")=="apt"
    tab.set_source_visible("APT",False)
    assert tab.source_filter.findData("apt")==-1
    tab.set_source_visible("APT",True)
    assert tab.source_filter.currentData()=="apt"
    tab.source_filter.setCurrentIndex(tab.source_filter.findData("python"))
    assert tab.tree.topLevelItemCount()==3
    tab.set_source_visible("Cargo",False)
    assert tab.source_filter.findData("rust")==-1
    assert tab.source_filter.currentData()=="python"


def test_scripts_loading_matches_apps_through_cache_scan_failure_and_retry(window):
    from threading import Event
    from gui.i18n import tr

    tab=window._scripts
    cache_release=Event()
    first_release=Event()
    retry_release=Event()
    tab.online=False

    def cache():
        assert cache_release.wait(5)
        return [],{},{}

    def local(*args):
        if not first_release.is_set():
            assert first_release.wait(5)
            raise RuntimeError("simulated scan failure")
        assert retry_release.wait(5)
        return [],{},[],{}

    with patch("gui.scripts_tab.read_cache",side_effect=cache), \
         patch("gui.scripts_tab.inventory",side_effect=local):
        try:
            window._tabs.setCurrentWidget(tab)
            window.show()
            QApplication.processEvents()
            overlay=tab.scan_overlay
            assert type(overlay) is type(window._scan_overlay)
            assert overlay.isVisible()
            assert overlay.geometry()==overlay.parentWidget().rect()
            assert overlay._sub_label.text()==tr("scripts.read_cache")
            assert tab.tree.topLevelItemCount()==0
            cache_release.set()
            wait_for(lambda:tab.job_phase=="scripts.scan_local")
            assert overlay.isVisible()
            assert overlay._sub_label.text()==tr("scripts.scan_local")

            first_release.set()
            wait_for(lambda:tab.job is None)
            assert "simulated scan failure" in tab.info.toPlainText()

            # A new scan starts even while the previous fade-out is pending.
            tab.reload()
            until=time.monotonic()+.35
            while time.monotonic()<until:
                QApplication.processEvents()
                time.sleep(.01)
            assert tab.job is not None and overlay.isVisible()
            assert not overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            retry_release.set()
            wait_for(lambda:tab.job is None and overlay.isHidden())
            assert tab.can_reload()
        finally:
            cache_release.set()
            first_release.set()
            retry_release.set()
            wait_for(lambda:tab.job is None)


def test_scripts_local_inventory_stays_usable_during_slow_registry(window,tmp_path):
    from threading import Event
    from core.scripts import Tool
    from gui.i18n import tr
    tab=window._scripts
    tab.cache_loaded=True
    tab.online=True
    tab.check_requested=True
    tool=Tool("pip","test-pkg","1",tmp_path/"package",tmp_path,(),(),0)
    entered=Event()
    release=Event()
    def network(tools, *, cancelled):
        entered.set()
        assert release.wait(5)
        return {},["simulated offline"]
    with patch("gui.scripts_tab.inventory",return_value=([tool],{},[],{})) as local, \
         patch("gui.scripts_tab.bounded_registry_check",side_effect=network):
        try:
            tab.refresh()
            assert tr("scripts.scan_local") in tab.info.toPlainText()
            wait_for(lambda:entered.is_set())
            assert tab.job is None and tab.registry_job is not None
            wait_for(tab.scan_overlay.isHidden)
            assert tab.registry_job is not None
            assert tab.tree.topLevelItemCount()==1
            assert tab.can_reload()
            assert tr("scripts.scan_registry") in tab.info.toPlainText()
            assert tr("scripts.working") not in tab.info.toPlainText()
            assert local.call_args.args[2] is False
        finally:
            release.set()
        wait_for(lambda:tab.registry_job is None)
    assert tr("scripts.registry_incomplete") in tab.info.toPlainText()
    assert tab.tree.topLevelItemCount()==1


def test_script_progress_replaces_lower_buttons_during_queue(window,tmp_path):
    from threading import Event
    from core.scripts import Tool
    entered,release=Event(),Event()
    tab=window._scripts
    tool=Tool("pip","example","1",tmp_path/"package",tmp_path,(),(),0)
    tab.tools={tool.key:tool}
    layout=tab.layout()
    assert layout.indexOf(tab.table_card)<layout.indexOf(tab.bottom_panel)
    assert tab.bottom_panel.layout().itemAt(0).widget()==tab.info_stack
    assert tab.bottom_panel.layout().itemAt(1).widget()==tab.action_stack
    assert tab.action_stack.indexOf(tab.actions_panel)!=tab.action_stack.indexOf(tab.cancel_update)
    assert not tab.actions_panel.isHidden()
    def update(tool,report,replacement,*,cancelled):
        report("download",43)
        entered.set()
        assert release.wait(5)
        report("install",70)
        return "updated","1 → 2"
    with patch.object(window,"_confirm_action",return_value=True), \
         patch("core.script_update.verify_installed_update",side_effect=update), \
         patch.object(tab,"reload"):
        try:
            tab.start_queue([tool])
            wait_for(lambda: entered.is_set() and tab.update_meter.bars["download"].value()==43)
            assert tab.actions_panel.isHidden() and not tab.cancel_update.isHidden()
            assert tab.info.isHidden() and not tab.update_meter.isHidden()
            assert tab.info_stack.currentWidget()==tab.update_meter
        finally:
            release.set()
        wait_for(lambda:tab.queue_result is None)
    assert not tab.actions_panel.isHidden() and tab.update_meter.isHidden()
    assert not tab.info.isHidden() and tab.cancel_update.isHidden()
    assert "1 → 2" in tab.info.toPlainText()


def test_script_remove_decline_never_launches_manager(window,tmp_path):
    from core.scripts import Tool
    tab=window._scripts
    tool=Tool("pip","example","1",tmp_path/"package",tmp_path,(),(),0)
    tab.tools={tool.key:tool}
    with patch.object(window,"_confirm_action",return_value=False), \
         patch("core.script_remove.verify_user_remove") as remove:
        tab.act("remove",tool)
        remove.assert_not_called()
    assert tool.key in tab.tools

def test_script_long_details_do_not_move_list_or_actions(window,tmp_path):
    from core.scripts import Tool
    tab=window._scripts
    brief=Tool("pip","brief","1",tmp_path/"short",tmp_path,(),(),0)
    long=Tool("pip","verbose","1",tmp_path/("p"*250),tmp_path,(),(),0)
    tab.tools={t.key:t for t in (brief,long)}
    tab.links={long.key:{"project:"+str(i):"Long related project description "+str(i) for i in range(80)}}
    tab.render()
    with patch.object(tab,"refresh"):
        window.resize(860,550)
        window._tabs.setCurrentWidget(tab)
        window.show()
        QApplication.processEvents()
    tab.tree.setCurrentItem(tab.tree.topLevelItem(0))
    QApplication.processEvents()
    original=(tab.tree.geometry(),tab.info.geometry(),tab.update.mapTo(tab,tab.update.rect().topLeft()))
    tab.tree.setCurrentItem(tab.tree.topLevelItem(1))
    QApplication.processEvents()
    assert "Long related project" in tab.info.toPlainText()
    assert tab.info.verticalScrollBar().maximum()>0
    assert (tab.tree.geometry(),tab.info.geometry(),tab.update.mapTo(tab,tab.update.rect().topLeft()))==original

@pytest.mark.parametrize("width", (720, 1100))
def test_scripts_section_title_matches_apps_style_and_tab_language(window, monkeypatch, width):
    from PySide6.QtWidgets import QLabel
    from gui import i18n

    tab=window._scripts
    with patch.object(tab,"refresh"):
        window.resize(width,565)
        window._tabs.setCurrentWidget(tab)
        window.show()
        QApplication.processEvents()
    assert type(tab.header) is type(window._apps_header)
    title=tab.header.findChild(QLabel,"sectionTitle")
    assert title.isVisible()
    assert tab.header.geometry().top()==window._tabs.widget(window._TAB_APPS).layout().contentsMargins().top()
    assert tab.toolbar.geometry().top()-tab.header.geometry().bottom()-1==5
    for language in ("uz","en","ru"):
        monkeypatch.setattr(i18n,"_language",language)
        window._apply_language()
        assert title.text()==window._tabs.tabText(window._TAB_SCRIPTS)==i18n.tr("scripts.title")


def test_script_compact_header_is_fixed_when_scrolling(window,tmp_path):
    from core.scripts import Tool
    tab=window._scripts
    items=[Tool("pip",f"example-{i:03}","1",tmp_path/str(i),tmp_path,(),(),0) for i in range(100)]
    tab.tools={tool.key:tool for tool in items}
    tab.only_updates.setChecked(False)
    tab.preferred_language=""
    tab.render()
    assert tab.layout().indexOf(tab.toolbar)<tab.layout().indexOf(tab.table_card)
    assert sum(tab.toolbar.layout().itemAt(i).widget() is not None
               for i in range(tab.toolbar.layout().count()))==7
    assert tab.summary.parentWidget()==tab.toolbar
    with patch.object(tab,"refresh"):
        window.resize(720,565)
        window._tabs.setCurrentWidget(tab)
        window.show()
        QApplication.processEvents()
    toolbar=tab.toolbar.geometry()
    assert tab.search.geometry().center().y()==tab.sort.geometry().center().y()
    assert 96<=tab.search.width()<=245 and tab.summary.geometry().right()<tab.toolbar.width()
    from PySide6.QtWidgets import QStyle,QStyleOptionComboBox
    for combo in (tab.source_filter,tab.sort):
        option=QStyleOptionComboBox()
        combo.initStyleOption(option)
        label_rect=combo.style().subControlRect(QStyle.ComplexControl.CC_ComboBox,option,
                                              QStyle.SubControl.SC_ComboBoxEditField,combo)
        assert label_rect.width()>=max(combo.fontMetrics().horizontalAdvance(combo.itemText(i))
                                       for i in range(combo.count()))
    apps_gap=window._tabs.widget(window._TAB_APPS).layout().spacing()
    assert apps_gap>0
    assert tab.table_card.geometry().top()-toolbar.bottom()-1==apps_gap
    header=tab.tree.header().mapTo(tab,tab.tree.header().rect().topLeft())
    bar=tab.tree.verticalScrollBar()
    assert bar.maximum()>0
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    assert tab.toolbar.geometry()==toolbar
    assert tab.tree.header().mapTo(tab,tab.tree.header().rect().topLeft())==header
    assert tab.tree.indexAt(tab.tree.viewport().rect().topLeft()).row()!=0


def test_script_lower_buttons_have_no_unused_footer_height(window):
    tab=window._scripts
    with patch.object(tab,"refresh"):
        window.resize(860,565)
        window._tabs.setCurrentWidget(tab)
        window.show()
        QApplication.processEvents()
    assert not tab.last_queue_summary
    footer=tab.bottom_panel.geometry()
    card=tab.table_card.geometry()
    assert footer.height()==tab.info_stack.height()==tab.info.height()
    assert footer.bottom()==tab.rect().bottom()
    assert footer.top()-card.bottom()-1==4
    idle_height=tab.action_stack.height()
    assert idle_height<=tab.actions_panel.sizeHint().height()+2
    assert tab.actions_panel.height()-tab.remove.geometry().bottom()-1<=2
    tab.queue_result={"updated":0,"skipped":0,"failed":0,"unchanged":0}
    tab.update_meter.start("example")
    tab.selection()
    QApplication.processEvents()
    assert tab.action_stack.currentWidget()==tab.cancel_update
    assert tab.info_stack.currentWidget()==tab.update_meter
    assert tab.update_meter.height()==footer.height()
    assert tab.update_meter.height()>=tab.update_meter.minimumSizeHint().height()
    assert tab.bottom_panel.geometry()==footer
    assert tab.table_card.geometry()==card
    tab.queue_result=None
    tab.selection()
    QApplication.processEvents()
    assert tab.action_stack.height()==idle_height
    assert tab.bottom_panel.geometry()==footer
    assert tab.table_card.geometry()==card

def test_script_action_panel_has_only_two_stacked_buttons_right_of_details(window):
    from PySide6.QtWidgets import QPushButton
    tab=window._scripts
    with patch.object(tab,"refresh"):
        window.resize(860,565)
        window._tabs.setCurrentWidget(tab)
        window.show()
        QApplication.processEvents()
    assert set(tab.actions_panel.findChildren(QPushButton))=={tab.update,tab.remove}
    update=tab.update.mapTo(tab.bottom_panel,tab.update.rect().topLeft())
    remove=tab.remove.mapTo(tab.bottom_panel,tab.remove.rect().topLeft())
    info=tab.info_stack.geometry()
    assert update.x()==remove.x()>info.right()
    assert update.y()+tab.update.height()<=remove.y()
    assert remove.y()<info.bottom()
    assert tab.update.width()==tab.remove.width()

def test_global_refresh_targets_current_tab(window):
    from gui.i18n import tr
    tab=window._scripts
    with patch.object(tab,"refresh"), patch.object(tab,"reload") as reload, \
         patch.object(window,"_start_scan") as scan:
        window._tabs.setCurrentWidget(tab)
        assert not hasattr(tab,"refresh_button")
        assert window._refresh_btn.toolTip()==tr("scripts.refresh_hint")
        window._refresh_btn.click()
        reload.assert_called_once()
        scan.assert_not_called()
        with patch.object(tab,"can_reload",return_value=False):
            window._sync_refresh_button()
            assert not window._refresh_btn.isEnabled()
            window._refresh_current_tab()
            reload.assert_called_once()
            window._tabs.setCurrentIndex(window._TAB_APPS)
            assert window._refresh_btn.isEnabled()
            window._refresh_btn.click()
            scan.assert_called_once()

def test_scripts_tab_is_after_apps_in_both_navigation_modes(window):
    from gui.i18n import tr
    assert window._tabs.indexOf(window._scripts)==1==window._TAB_APPS+1
    assert window._navigation.item(1).text()==tr("scripts.title")
    with patch.object(window._scripts,"refresh"):
        window._navigation.setCurrentRow(1)
        assert window._tabs.currentWidget() is window._scripts
    window._tabs.setCurrentIndex(window._TAB_ERRORS)
    assert window._navigation.currentRow()==window._TAB_ERRORS

def test_scripts_cancel_queue_leaves_started_manager_to_finish(window,tmp_path):
    from threading import Event
    from core.scripts import Tool
    tab=window._scripts
    tools=[Tool("pip",name,"1",tmp_path/name,tmp_path,(),(),0) for name in ("one","two")]
    tab.tools={tool.key:tool for tool in tools}
    running,release=Event(),Event()
    called=[]
    def process(tool,report,replacement,*,cancelled):
        called.append(tool.name)
        report("install",None)
        running.set()
        assert release.wait(5)
        assert cancelled()
        return "updated","1 → 2"
    with patch.object(window,"_confirm_action",return_value=True), \
         patch("core.script_update.verify_installed_update",side_effect=process),patch.object(tab,"reload"):
        try:
            tab.start_queue(tools)
            wait_for(lambda:running.is_set())
            tab.cancel_update.click()
            assert tab.queue_result["skipped"]==1 and tab.update_meter.cancelling
            assert tab.job is not None
        finally:
            release.set()
        wait_for(lambda:tab.queue_result is None)
    assert called==["one"]
    assert "1 → 2" in tab.info.toPlainText()


def test_script_details_reuse_apps_dialog_and_button_styles(window,tmp_path):
    from core.scripts import Tool
    from gui.app_detail_dialog import AppDetailDialog,_DetailRow
    from gui.widgets import UpdateButton,RemoveButton
    from gui.i18n import tr
    from PySide6.QtWidgets import QLabel
    tab=window._scripts
    tool=Tool("pip","example","1",tmp_path/"package",tmp_path,(),(),0,description="Native details")
    def inspect(dialog):
        assert isinstance(dialog,AppDetailDialog)
        assert dialog._launch_btn.isHidden()
        assert isinstance(dialog._update_btn,UpdateButton) and isinstance(dialog._remove_btn,RemoveButton)
        rows=[row.findChildren(QLabel)[0].text() for row in dialog.findChildren(_DetailRow)]
        assert rows[:3]==[tr("detail.source"),tr("detail.identifier"),tr("detail.version")]
        assert tr("detail.description") in rows
    with patch.object(AppDetailDialog,"exec",inspect):
        tab.details(tool)
    assert type(tab.update) is UpdateButton and type(tab.remove) is RemoveButton


def test_disk_bar_renders_in_header_and_opens_color_breakdown(window):
    from PySide6.QtWidgets import QLabel
    from core.disk_usage import DiskUsage
    from gui.i18n import tr

    bar=window._disk_map
    sample=DiskUsage(10*1024**3, (("apps", 2*1024**3), ("scripts", 1024**3),
                                  ("other", 3*1024**3), ("free", 4*1024**3)), "/")
    window.resize(720,565)
    window.show()
    with patch("gui.disk_map.measure_disk",return_value=sample):
        window._refresh_disk()
        wait_for(lambda:bar.worker is None)
    assert bar.usage==sample
    assert window._subtitle_label.mapTo(bar.parentWidget(),window._subtitle_label.rect().topRight()).x()<bar.x()
    assert bar.geometry().right()<window._language_label.x()
    assert not bar.grab().isNull()
    assert tr("disk.scripts") in bar.toolTip()
    def inspect(dialog):
        assert {tr("disk."+key) for key, _ in sample.segments} <= {
            label.text() for label in dialog.findChildren(QLabel)}
        return QDialog.DialogCode.Rejected
    with patch.object(QDialog,"exec",inspect):
        bar.click()


def test_disk_map_lifts_slice_and_names_even_subpixel_storage(window):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QToolTip
    from core.disk_usage import DiskUsage
    from gui.i18n import tr

    bar=window._disk_map
    gb=1024**3
    bar.usage=DiskUsage(100*gb, (("apps", 15*gb), ("scripts", 128),
                                 ("free", 85*gb-128), ("cache", 0)), "/")
    window.resize(720,565)
    window.show()
    QApplication.processEvents()
    boundaries={name:area for name, _, area in bar.segment_rects()}
    assert boundaries["scripts"].width()>=2
    assert "cache" not in boundaries
    assert abs(boundaries["free"].right()-bar.track_rect().right())<.01

    def move_to(name):
        point=boundaries[name].center()
        event=QMouseEvent(QMouseEvent.Type.MouseMove, point, QPointF(bar.mapToGlobal(point.toPoint())),
                          Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(bar,event)

    with patch.object(QToolTip,"showText") as show, patch.object(QToolTip,"hideText") as hide:
        move_to("scripts")
        assert bar.hovered=="scripts"
        assert show.call_args.args[1]==f"{tr('disk.scripts')} · 128 B"
        wait_for(lambda: bar.lift.get("scripts",0)>.99)
        assert not bar.grab().isNull()
        move_to("apps")
        assert show.call_args.args[1]==f"{tr('disk.apps')} · 15.0 GiB"
        wait_for(lambda: bar.lift.get("apps",0)>.99 and bar.lift.get("scripts",0)<.01)
        assert boundaries=={name:area for name, _, area in bar.segment_rects()}
        from PySide6.QtCore import QEvent
        QApplication.sendEvent(bar,QEvent(QEvent.Type.Leave))
        assert bar.hovered is None
        hide.assert_called_once()
        wait_for(lambda:not bar.lift)


def test_apt_tab_keeps_cli_and_hides_desktop_duplicates_from_old_cache(window,tmp_path):
    from core.scripts import Tool
    from gui.scripts_tab import inventory

    tab=window._scripts
    cli=Tool("APT","cli-tool","1",tmp_path,tmp_path,(),(),0)
    desktop=Tool("APT","desktop-app:amd64","1",tmp_path,tmp_path,(),(),0)
    also_graphical=Tool("APT","has-launcher","1",tmp_path,tmp_path,(),(),0)
    tab.tools={tool.key:tool for tool in (cli, desktop)}
    tab.render()
    tab.source_filter.setCurrentIndex(tab.source_filter.findData("apt"))
    assert tab.tree.topLevelItemCount()==2

    tab.invalidate([App("Desktop app","apt","desktop-app","","",""),
                    App("Unrelated GUI","flatpak","cli-tool","","","")])
    assert tab.tree.topLevelItemCount()==1
    assert tab.tree.topLevelItem(0).text(0)==cli.name
    assert tab.can_update(cli)
    assert not tab.can_update(desktop) and not tab.can_remove(desktop)
    tab.set_system(True)
    assert tab.tree.topLevelItemCount()==1

    with patch("gui.scripts_tab.scan",return_value=([],[])), \
         patch("gui.scripts_tab.apt_inventory",return_value=[cli, also_graphical]), \
         patch("gui.scripts_tab.apt_desktop_packages",return_value={"has-launcher"}), \
         patch("gui.scripts_tab.write_cache"):
        result=inventory((),(),refresh_updates=False)
    assert result[0]==[cli]


def test_cleaning_reports_freed_space_in_result_and_keeps_it_on_tab(window):
    from gui.i18n import tr

    window._tabs.setCurrentIndex(window._TAB_CLEANER)
    window.show()
    window._chk_apt_cache.setChecked(True)
    with patch.object(window, "_confirm_action", return_value=True), \
         patch("gui.clean_worker.clean_apt_cache", return_value=(True, "fixture")), \
         patch("gui.clean_worker.cleanup_free_space", side_effect=[{1:1024}, {1:1024+2*1024**2}]), \
         patch.object(QMessageBox, "information") as info:
        window._start_clean_btn.click()
        wait_for(lambda: info.called)
    result = tr("cleaner.space_freed", amount="2.0 MiB")
    assert window._clean_summary.isVisible()
    assert window._clean_summary.text() == result
    assert result in window._clean_terminal.toPlainText()
    assert result in info.call_args.args[2]


def test_script_residue_cleaning_is_opt_in_and_reports_count(window):
    from gui.i18n import tr

    window._tabs.setCurrentIndex(window._TAB_CLEANER)
    window.show()
    assert not window._chk_script_residue.isChecked()
    window._chk_script_residue.setChecked(True)
    with patch.object(window, "_confirm_action", return_value=True) as confirmation, \
         patch("gui.clean_worker.residue_locations", return_value=()), \
         patch("gui.clean_worker.cleanup_free_space", side_effect=[{1:1024}, {1:2048}]), \
         patch("gui.clean_worker.clean_script_residue", return_value=(2, 0)), \
         patch.object(QMessageBox, "information") as info:
        window._start_clean_btn.click()
        wait_for(lambda: info.called)
    assert tr("cleaner.script_residue_scope") in confirmation.call_args.args[1]
    assert tr("cleaner.script_residue_result", removed=2, failed=0) in window._clean_terminal.toPlainText()
    assert "1.0 KiB" in window._clean_summary.text()


@pytest.mark.parametrize("transaction", [False, True])
def test_close_cancels_scripts_registry_without_interrupting_transaction(window,tmp_path,transaction):
    from threading import Event
    from core.scripts import Tool
    from gui.scripts_tab import ScriptJob

    tab=window._scripts
    entered=Event()
    cancelled=Event()
    finished_writing=Event()
    release=Event()
    forced=Event()
    tab.online=tab.registry_pending=True
    tool=Tool("pip","example","1",tmp_path/"package",tmp_path,(),(),0)
    tab.tools={tool.key:tool}
    window.show()

    def network(_tools, *, cancelled):
        entered.set()
        until=time.monotonic()+5
        while not cancelled() and not forced.is_set() and time.monotonic()<until:
            forced.wait(.01)
        if cancelled():
            cancelled_event.set()
        return {},[]

    cancelled_event=cancelled
    def active_write():
        if release.wait(5):
            finished_writing.set()

    with patch("gui.scripts_tab.bounded_registry_check",side_effect=network):
        try:
            tab.start_registry_check()
            wait_for(entered.is_set)
            worker=ScriptJob(active_write,window) if transaction else None
            if worker:
                worker.start()
            window.close()
            wait_for(lambda:cancelled.is_set() and tab.registry_job is None)
            if worker:
                assert worker.isRunning() and window.isVisible()
                assert not finished_writing.is_set()
                release.set()
            wait_for(lambda:not window.isVisible())
            assert not transaction or finished_writing.is_set()
        finally:
            forced.set()
            release.set()
            wait_for(lambda:tab.registry_job is None)
