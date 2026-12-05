from unittest.mock import patch
from types import SimpleNamespace
import subprocess

from core.operation_plan import plan_package_operation


def test_apt_simulation_is_read_only_and_reports_changes():
    result = SimpleNamespace(returncode=0, stdout="Remv demo [1.0]\n", stderr="")
    with patch("core.operation_plan.subprocess.run", return_value=result) as run:
        plan = plan_package_operation("apt", "remove", "demo")
    assert plan.known and not plan.error and "Remv demo" in plan.summary
    assert "-s" in run.call_args.args[0]
    assert "--" in run.call_args.args[0]
    assert "pkexec" not in run.call_args.args[0]


def test_unsafe_identifier_and_essential_removal_are_rejected():
    assert plan_package_operation("apt", "remove", "--purge").error
    result = SimpleNamespace(returncode=0, stdout="The following essential packages will be removed", stderr="")
    with patch("core.operation_plan.subprocess.run", return_value=result):
        assert plan_package_operation("apt", "remove", "demo").error


def test_unknown_backend_and_timeout_are_not_misrepresented_as_safe():
    plan = plan_package_operation("flatpak", "update", "org.example.App")
    assert not plan.known and not plan.error and "aniq" in plan.summary
    with patch("core.operation_plan.subprocess.run", side_effect=subprocess.TimeoutExpired("apt-get", 45)):
        assert plan_package_operation("apt", "update", "demo").error


def test_fingerprint_changes_when_simulation_changes():
    with patch("core.operation_plan.subprocess.run", side_effect=[
        SimpleNamespace(returncode=0, stdout="Remv a", stderr=""),
        SimpleNamespace(returncode=0, stdout="Remv a\nRemv b", stderr=""),
    ]):
        assert plan_package_operation("apt", "remove", "demo").fingerprint != plan_package_operation("apt", "remove", "demo").fingerprint
