from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import script_remove
from core.operation_plan import plan_package_operation
from core.scripts import Tool


def test_purge_refuses_cascade_and_executes_only_selected_package():
    target=Tool("APT","demo","1",Path("/var/lib/dpkg/status"),Path("/"),(),(),0)
    cascade=SimpleNamespace(returncode=0,stdout="Purg demo [1]\nPurg depends-on-demo [1]",stderr="")
    just_one=SimpleNamespace(returncode=0,stdout="Purg demo [1]",stderr="")
    with patch("core.operation_plan.subprocess.run",return_value=cascade):
        assert plan_package_operation("apt","purge","demo").error
    with patch("core.operation_plan.subprocess.run",return_value=just_one), \
         patch.object(script_remove,"apt_inventory",return_value=[target]), \
         patch.object(script_remove,"run_streamed",return_value=(0,"")) as run, \
         patch.object(script_remove,"apt_purged",return_value=False):
        plan=plan_package_operation("apt","purge","demo")
        assert not plan.error
        assert not script_remove.verify_apt_purge(target,plan)[0]
        assert run.call_args.args[0]==["pkexec","dpkg","--purge","--","demo"]


def test_apt_config_files_state_is_not_full_removal():
    reply=SimpleNamespace(returncode=0,stdout="config-files",stderr="")
    with patch.object(script_remove.subprocess,"run",return_value=reply):
        assert not script_remove.apt_purged("demo")
    reply.returncode=1
    reply.stdout=""
    reply.stderr="dpkg-query: no packages found matching demo"
    with patch.object(script_remove.subprocess,"run",return_value=reply):
        assert script_remove.apt_purged("demo")


def test_native_success_with_installed_files_remaining_is_not_reported_as_complete(tmp_path):
    location=tmp_path/"node_modules/demo/package.json"
    location.parent.mkdir(parents=True)
    location.write_text('{"name":"demo","version":"1"}')
    target=Tool("npm","demo","1",location,tmp_path,(),(),0,project_local=True)
    with patch.object(script_remove,"installed_copy",side_effect=[target,None]), \
         patch.object(script_remove,"operate",return_value=(True,"")) as native:
        ok,detail=script_remove.verify_user_remove(target)
    assert not ok and "installed files remain" in detail and location.exists()
    native.assert_called_once_with(target,"remove")
