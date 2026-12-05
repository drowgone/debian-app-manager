import sys
from unittest.mock import patch

import pytest

from core import update_progress as progress
from core.updater import apt_sizes


def test_apt_exact_candidate_size_and_unknown():
    metadata = "Package: demo\nVersion: 2\nArchitecture: amd64\nInstalled-Size: 987654\nSize: 1048576\n"
    with patch("core.updater._run_check", return_value=(None, metadata)):
        assert apt_sizes({"demo:amd64": "2", "other": "1"}) == {"demo:amd64": "1.0 MiB"}


def test_apt_split_records_and_terminal_failure():
    def stream(command, consume, **kwargs):
        assert kwargs["terminal_output"]
        assert not any("Status-Fd" in arg for arg in command)
        consume("35% [1 demo]\rProgr")
        consume("ess: [ 24%]\r\nSetting up demo (2) ...\n")
        consume("Progress: [ 27%]\ndpkg: error: disk full\n")
        return 1, "disk full"
    events = []
    with patch.object(progress, "run_streamed", stream), pytest.raises(RuntimeError, match="disk full"):
        progress.apt_update("demo", lambda *event: events.append(event))
    assert events == [("download", 35), ("download", 100), ("install", 24), ("install", 27)]


def test_flatpak_stops_before_deploy_on_download_error():
    def stream(command, consume, **kwargs):
        assert "--no-deploy" in command
        consume("Updating 2/3… ███ 40%\n")
        return 1, "network lost"
    events = []
    with patch.object(progress, "run_streamed", stream), pytest.raises(RuntimeError, match="network lost"):
        progress.flatpak_update("org.demo.App", lambda *event: events.append(event))
    assert events == [("download", 0), ("download", 46)]


def test_snap_reports_native_bytes_and_completed_tasks():
    change = {"ready": True, "status": "Error", "err": "install failed", "tasks": [
        {"kind": "download-snap", "status": "Done", "progress": {"done": 500, "total": 500}},
        {"kind": "mount-snap", "status": "Done"}, {"kind": "link-snap", "status": "Error"}]}
    events = []
    with patch.object(progress.subprocess, "run") as run, patch.object(progress, "snap_result", return_value=change):
        run.return_value.stdout = "12"
        run.return_value.returncode = 0
        with pytest.raises(RuntimeError, match="install failed"):
            progress.snap_update("demo", lambda *event: events.append(event))
    assert events == [("download", 100), ("download", 100), ("install", 50), ("error", 0)]

def test_apt_progress_keeps_stdout_open_in_child_commands():
    """Check the real PTY path without touching the host package database."""
    from core.command import run_streamed

    # Model a package manager spawning a maintainer process and reporting
    # progress, without requiring privileges or modifying any packages.
    child = "import os; assert os.isatty(1); os.write(1, b'script stdout\\n'); os.write(2, b'script stderr\\n')"
    parent = (
        "import os, subprocess, sys; assert os.read(0, 1) == b''; "
        "subprocess.run([sys.executable, '-c', sys.argv[1]], check=True); "
        "print('Progress: [100%]', flush=True)"
    )
    chunks = []
    code, tail = run_streamed([sys.executable, "-c", parent, child], chunks.append, terminal_output=True)
    assert code == 0, tail
    assert "script stdout" in tail and "script stderr" in tail
    assert "Progress: [100%]" in "".join(chunks)


def test_apt_can_update_target_even_when_transaction_reports_another_error():
    with patch.object(progress, "apt_installed_version", side_effect=["1", "2"]), \
         patch.object(progress, "stream_lines", side_effect=RuntimeError("another package failed")) as stream:
        result = progress.apt_update("one:amd64", lambda *_: None)
    assert result.detail == "another package failed"
    cmd = stream.call_args.args[0]
    assert cmd[-2:] == ["--", "one:amd64"] and "--no-remove" in cmd


def test_apt_does_not_report_success_for_unconfigured_target():
    with patch.object(progress, "apt_installed_version", side_effect=["1", None]), \
         patch.object(progress, "stream_lines", side_effect=RuntimeError("configuration failed")):
        with pytest.raises(RuntimeError, match="configuration failed"):
            progress.apt_update("one", lambda *_: None)
