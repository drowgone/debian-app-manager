import json
import os
from pathlib import Path
from unittest.mock import patch

from core import scripts


def make_dist(site, name, commands=(), deps=()):
    dist = site / (name + "-1.dist-info")
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Name: " + name + "\nVersion: 1\n" +
                                   "".join("Requires-Dist: " + dep + "\n" for dep in deps))
    (dist / "RECORD").write_text(f"{dist.name}/METADATA,,\n")
    (dist / "entry_points.txt").write_text("[console_scripts]\n" +
                                          "".join(f"{cmd}=demo:main\n" for cmd in commands))


def test_user_boundary_and_environment_identity(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    project = home / "demo"
    site = home / ".local/lib/python3.13/site-packages"
    project_site = project / ".venv/lib/python3.13/site-packages"
    for directory in (site, project_site):
        make_dist(directory, "helper", ["helper"])
    (project / ".venv/pyvenv.cfg").touch()
    make_dist(site, "parent", deps=["helper>=1"])
    make_dist(site, "pip")
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)
    for name in ("helper", "loose", "desktop"):
        file = bindir / name
        file.write_text("#!/bin/sh\nexit 0\n")
        file.chmod(0o755)
    outside = tmp_path / "system"
    outside.write_text("#!/bin/sh")
    (bindir / "redirect").symlink_to(outside)
    with patch.object(scripts.site, "getusersitepackages", return_value=str(site)), \
         patch.object(scripts.site, "getuserbase", return_value=str(home / ".local")), \
         patch.object(scripts.shutil, "which", return_value=None):
        tools, _ = scripts.scan([project], [str(bindir / "desktop")])
    helpers = [t for t in tools if t.name == "helper"]
    assert len(helpers) == 2 and len({t.key for t in helpers}) == 2
    assert {t.name for t in tools} == {"helper", "parent", "loose"}
    assert next(t for t in tools if t.name == "parent").requires == ("helper",)
    loose = next(t for t in tools if t.name == "loose")
    copy = home / "replacement"
    copy.write_text("#!/bin/sh\necho newer\n")
    assert scripts.operate(loose, "update", copy)[0]
    assert loose.location.read_bytes() == copy.read_bytes()
    assert os.access(loose.location, os.X_OK)
    assert scripts.operate(loose, "remove")[0] and not loose.location.exists()
    assert outside.exists()


def test_project_npm_scope_and_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"
    package = project / "node_modules/@acme/tool"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "@acme/tool", "version": "1", "bin": {"demo": "bin.js"}}))
    (project / "package.json").write_text(json.dumps({"devDependencies": {"@acme/tool": "^1"}}))
    (project / "requirements.txt").write_text("Alpha_Pkg>=1\n")
    assert scripts.declared(project)["pip"] == {"alpha-pkg"}
    item, = scripts.npm_tools(project, True)
    with patch.object(scripts, "run_streamed", return_value=(0, "")) as run:
        assert scripts.operate(item, "remove")[0]
    assert run.call_args.args[0][1:] == ["--prefix", str(project), "--save", "uninstall", "--", "@acme/tool"]


def test_pip_refuses_mismatched_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    make_dist(tmp_path, "demo")
    tool, = scripts.python_tools(tmp_path, tmp_path, "python")
    with patch.object(scripts.subprocess, "run") as probe, patch.object(scripts, "run_streamed") as mutate:
        probe.return_value.stdout = "Location: /usr/lib/python3/dist-packages\n"
        probe.return_value.returncode = 0
        assert not scripts.operate(tool, "remove")[0]
    mutate.assert_not_called()


def test_isolated_managers_only_offer_the_main_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for manager in ("pipx", "uv"):
        root = tmp_path / manager
        env = (root / "venvs" if manager == "pipx" else root) / "demo"
        site = env / "lib/python3.13/site-packages"
        make_dist(site, "demo", ["demo"])
        make_dist(site, "helper", ["internal"])
        if manager == "pipx":
            (env / "pipx_metadata.json").write_text('{"main_package":{"package":"demo"}}')
        else:
            (env / "uv-receipt.toml").write_text("[tool]\n")
        tool, = scripts.isolated_tools(manager, root)
        assert tool.commands == ("demo",)
        with patch.object(scripts, "run_streamed", return_value=(0, "")) as run:
            assert scripts.operate(tool, "update")[0]
        assert run.call_args.args[0][-2:] == ["upgrade", "demo"]
        assert run.call_args.kwargs["env"]["UV_TOOL_DIR" if manager == "uv" else "PIPX_HOME"] == str(root)


def test_cargo_and_ruby_user_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cargo = tmp_path / "cargo"
    (cargo / "bin").mkdir(parents=True)
    (cargo / "bin/demo").touch()
    (cargo / ".crates2.json").write_text(json.dumps({"installs": {
        "demo 1 (registry+https://github.com/rust-lang/crates.io-index)":
        {"bins": ["demo"], "features": ["fast"], "no_default_features": True}
    }}))
    tool, = scripts.cargo_tools(cargo)
    assert tool.registry and tool.options == ("--no-default-features", "--features", "fast")
    ruby = tmp_path / "ruby"
    for directory in ("specifications", "bin", "gems/demo-1.0/exe"):
        (ruby / directory).mkdir(parents=True)
    (ruby / "bin/demo").touch()
    (ruby / "gems/demo-1.0/exe/demo").touch()
    (ruby / "specifications/demo-1.0.gemspec").write_text("# stub: demo 1.0 ruby lib\nraise 'never evaluate'\n")
    tool, = scripts.ruby_tools(ruby)
    with patch.object(scripts, "run_streamed", return_value=(0, "")) as run:
        assert scripts.operate(tool, "remove")[0]
    assert "--abort-on-dependent" in run.call_args.args[0]


def test_pip_uninstall_does_not_use_record_paths_outside_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "env"
    directory = root / "lib/python3.13/site-packages"
    make_dist(directory, "demo")
    tool, = scripts.python_tools(directory, root, "python")
    assert scripts.pip_remove_is_scoped(tool)
    with (tool.location / "RECORD").open("a") as record:
        record.write(str(tmp_path / "outside-env") + ",,\n")
    with patch.object(scripts, "run_streamed") as mutate:
        assert not scripts.operate(tool, "remove")[0]
    mutate.assert_not_called()


def test_installed_size_counts_scope_and_ignores_links(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    bundle = tmp_path / "owned"
    bundle.mkdir()
    (bundle / "file").write_bytes(b"data")
    os.link(bundle / "file", bundle / "same")
    (bundle / "empty").touch()
    (tmp_path / "outside").write_bytes(b"x" * 200)
    (bundle / "link").symlink_to(tmp_path / "outside")
    assert scripts.installed_bytes((bundle,), bundle, recursive=True) == 4
    assert scripts.installed_bytes((bundle / "missing",), bundle) is None
    assert scripts.installed_bytes((bundle / "empty",), bundle) == 0


def test_pip_update_honors_project_constraint_and_native_progress(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from core.script_update import PackageProgress
    monkeypatch.setenv("HOME", str(tmp_path))
    root=tmp_path/"project"
    env=root/".venv"
    site=env/"lib/python3.13/site-packages"
    make_dist(site,"demo")
    (env/"pyvenv.cfg").touch()
    (root/"requirements.txt").write_text("demo>=1,<2\n")
    tool,=scripts.python_tools(site,env,str(env/"bin/python"))
    events=[]
    def run(cmd,consume,**kwargs):
        assert cmd[0]==str(env/"bin/python")
        assert cmd[-1]=="demo<2,>=1"
        assert cmd[-3:-1]==["--progress-bar","raw"]
        consume("Progress 27 of 100\nInstalling collected packages: demo\n")
        return 0,"OK"
    probe=SimpleNamespace(returncode=0,stdout=f"Location: {site}\n",stderr="")
    help_result=SimpleNamespace(returncode=0,stdout="--progress-bar [auto, on, off, raw]",stderr="")
    with patch.object(scripts.subprocess,"run",side_effect=[probe,help_result]),patch.object(scripts,"run_streamed",run):
        assert scripts.operate(tool,"update",report=lambda *event:events.append(event))[0]
    assert events==[("download",None),("download",27),("download",100),("install",None)]
    (root/"uv.lock").touch()
    from core.script_update import python_requirement
    import pytest
    with pytest.raises(ValueError,match="Project lockfile"):
        python_requirement(tool)


def test_script_update_reports_copy_and_origin(tmp_path,monkeypatch):
    from core.script_update import origin_path
    monkeypatch.setenv("HOME",str(tmp_path))
    bindir=tmp_path/"bin"; bindir.mkdir()
    old=bindir/"clip"; old.write_text("#!/bin/sh\n")
    replacement=tmp_path/"clip-next"; replacement.write_text("#!/bin/sh\nexit 0\n")
    tool=scripts.Tool("script","clip","",old,bindir,("clip",),(),0)
    events=[]
    assert origin_path(tool)==old
    assert scripts.operate(tool,"update",replacement,report=lambda *event:events.append(event))[0]
    assert events[0]==("download_skipped",None) and events[-1]==("install",100)
    assert old.read_bytes()==replacement.read_bytes()


def test_manager_exit_zero_is_not_necessarily_an_upgrade(tmp_path, monkeypatch):
    from core.script_update import verify_installed_update
    monkeypatch.setenv("HOME",str(tmp_path))
    project=tmp_path/"project"
    (project/"node_modules/tool").mkdir(parents=True)
    (project/"package.json").write_text('{"dependencies":{"tool":"^1.0.0"}}')
    meta=project/"node_modules/tool/package.json"
    meta.write_text('{"name":"tool","version":"1.0.0"}')
    tool,=scripts.npm_tools(project,True)
    calls=[]
    def fake_manager(cmd,callback,env):
        calls.append(cmd)
        return 0,"up to date"
    with patch.object(scripts,"run_streamed",fake_manager):
        outcome=verify_installed_update(tool,lambda *_:None)
    assert outcome==("unchanged","1.0.0")
    assert "npm" in Path(calls[0][0]).name
    assert calls[0][1:3]==["--prefix",str(project)]
    assert calls[0][-3:]==["update","--","tool"]
