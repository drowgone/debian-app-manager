import json
from pathlib import Path
from unittest.mock import patch

from core import scripts_catalog as catalog
from core.scripts import Tool, declared
from core.updater import UpdateResult


def test_apt_system_defaults_and_exact_sizes():
    def row(name, priority, essential="no", deps=""):
        return "\t".join([name,"installed","1","10",essential,priority,"https://example.org",
                          "summary",deps,"",name])
    sample = "\n".join([row("cli","optional",deps="runtime (>= 1), helper | other"),
                        row("systemd","optional"),row("core","important"),
                        row("essential","optional","yes"),row("not-manual","optional")])
    with patch.object(catalog,"checked",side_effect=["cli\nsystemd\n",sample]):
        tools = list(catalog.apt_inventory())
    assert [t.name for t in tools if catalog.visible(t)] == ["cli"]
    assert set(tools[0].requires) == {"runtime","helper","other"}
    assert [t.name for t in tools if catalog.visible(t,True)] == ["cli","systemd","core","essential"]
    assert not catalog.visible(tools[0],blacklist=["apt:cl*"])
    metadata = "Package: cli\nArchitecture: amd64\nVersion: 2\nSize: 1200\nInstalled-Size: 12\n"
    with patch.object(catalog,"check_apt_updates",return_value=UpdateResult("apt","ok",{"cli":"2"})), \
         patch.object(catalog,"checked",return_value=metadata):
        updates,_ = catalog.apt_metadata(tools)
    assert updates[tools[0].key] == catalog.UpdateInfo("2",1200,2048)


def test_python_manifest_evidence_and_root_discovery(tmp_path,monkeypatch):
    monkeypatch.setenv("HOME",str(tmp_path))
    root=tmp_path/"projects"
    for target in (root/"client",root/"node_modules"/"library"):
        target.mkdir(parents=True)
        (target/"Pipfile").write_text('[packages]\nrequests="*"\n')
    project=root/"client"
    (project/"requirements.txt").write_text("requests>=1\n")
    assert catalog.discover_projects([str(root)]) == [str(root),str(project)]
    manifests=declared(project)
    assert manifests["pip"]=={"requests"}
    assert manifests["@pip:requests"]=={str(project/"Pipfile"),str(project/"requirements.txt")}


def test_cache_roundtrip_and_registry_network_is_opt_in(tmp_path,monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME",str(tmp_path))
    tool=Tool("pip","sample","1",tmp_path/"package",tmp_path,(),(),0)
    update=catalog.UpdateInfo("2",None,None)
    data={str(tmp_path):{"pip":{"sample"}}}
    catalog.write_cache([tool],data,{tool.key:update})
    assert catalog.read_cache()==([tool],data,{tool.key:update})
    with patch.object(catalog,"get_json") as get:
        assert catalog.check_updates([tool],False)==({},[])
        get.assert_not_called()
    sample={"info":{"version":"2"},"urls":[{"size":1},{"size":2}]}
    with patch.object(catalog,"get_json",return_value=sample):
        assert catalog.check_updates([tool],True)[0][tool.key]==update


def test_versions_are_compared_numerically():
    assert catalog.newer("1.9","1.10")
    assert not catalog.newer("2","1.10")


def test_registry_hard_timeout_returns_control_to_tab():
    import subprocess
    import sys

    launch = subprocess.Popen
    processes = []
    def sleeping_child(_command, **kwargs):
        child = launch([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
        processes.append(child)
        return child

    with patch.object(catalog.subprocess,"Popen",side_effect=sleeping_child):
        changes,notices=catalog.bounded_registry_check([],timeout=.15)
    assert not changes and "time limit" in notices[0]
    assert len(processes)==1 and processes[0].returncode is not None


def test_registry_cancel_terminates_and_reaps_network_process():
    import subprocess
    import sys
    from threading import Event, Timer
    from time import monotonic

    launch = subprocess.Popen
    processes = []
    cancelled = Event()
    timer = Timer(.15,cancelled.set)
    def sleeping_child(_command, **kwargs):
        child = launch([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
        processes.append(child)
        timer.start()
        return child

    try:
        with patch.object(catalog.subprocess,"Popen",side_effect=sleeping_child):
            started=monotonic()
            assert catalog.bounded_registry_check([],cancelled=cancelled.is_set)==({},[])
        assert monotonic()-started<2
        assert len(processes)==1 and processes[0].returncode is not None
    finally:
        timer.cancel()


def test_apt_headless_requires_cli_or_service_evidence_and_rejects_gui_without_launcher(tmp_path):
    def classify(name, paths, *, section="utils", synopsis="Package", deps="", optional=""):
        (tmp_path / f"{name}.list").write_text("\n".join(paths), encoding="utf-8")
        return catalog.apt_headless(name, section, synopsis, deps, optional, info_dir=tmp_path)

    assert classify("curl", ["/usr/bin/curl"], deps="libc6, libcurl4t64")
    assert classify("daemon", ["/usr/lib/systemd/system/daemon.service"])
    assert not classify("unclassified", ["/usr/share/doc/unknown/copyright"])
    assert not classify("xeyes", ["/usr/bin/xeyes"], section="x11")
    assert not classify("hidden-ui", ["/usr/bin/tool", "/usr/share/applications/helper.desktop"])
    assert not classify("qt-tool", ["/usr/bin/tool"], deps="libc6 | libqt6widgets6, libzstd1")
    assert not classify("gtk-tool", ["/usr/bin/tool"], deps="libgtk-4-1 (>= 4)")
    assert not classify("emulator", ["/usr/bin/emu"], optional="guest-utils, emu-gui (>= 1)")
    assert not classify("about-tool", ["/usr/bin/tool"], synopsis="A graphical frontend")
    assert not catalog.apt_headless("missing", "utils", "Package", "", "", info_dir=tmp_path)

    with patch.object(catalog,"parse_desktop_entry",return_value={"Type":"Application", "Terminal":"true"}):
        assert classify("terminal-tool", ["/usr/bin/tool", "/usr/share/applications/tool.desktop"])
    with patch.object(catalog,"parse_desktop_entry",return_value={"Type":"Application", "NoDisplay":"true"}):
        assert not classify("hidden-tool", ["/usr/bin/tool", "/usr/share/applications/tool.desktop"])


def test_apt_inventory_headless_mode_uses_package_metadata():
    row = "\t".join(["terminal","installed","1","10","no","optional","","Package",
                     "libc6","required-helper","terminal","utils","helper","manual"])
    with patch.object(catalog,"checked",side_effect=["terminal\n",row]), \
         patch.object(catalog,"apt_headless", return_value=True) as classifier:
        assert [t.name for t in catalog.apt_inventory(headless_only=True)]==["terminal"]
    classifier.assert_called_once_with("terminal","utils","Package","libc6,required-helper","helper")
