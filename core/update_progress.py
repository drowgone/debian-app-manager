"""Read native package-manager progress while the transaction runs."""

import http.client
import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass

from core.command import run_streamed


def snap_result(path):
    class SnapConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect("/run/snapd.socket")

    connection = SnapConnection("localhost", timeout=10)
    try:
        connection.request("GET", "/v2/" + path)
        response = connection.getresponse()
        data = json.loads(response.read())
        if response.status != 200:
            raise OSError(str(data.get("result", response.reason)))
        return data["result"]
    finally:
        connection.close()


def stream_lines(command, on_line, *, terminal_output=False):
    pending = ""
    def consume(chunk):
        nonlocal pending
        records = (pending + chunk).replace("\r", "\n").split("\n")
        pending = records.pop()[-8192:]
        for line in records:
            on_line(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line))

    code, detail = run_streamed(command, consume, env={**os.environ, "LC_ALL": "C"}, terminal_output=terminal_output)
    if pending:
        on_line(pending)
    if code:
        raise RuntimeError(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", detail).replace("\r", "\n").strip() or f"Exit {code}")


@dataclass(frozen=True)
class UpdateNotice:
    detail: str


def apt_installed_version(identifier):
    try:
        result = subprocess.run(
            ["dpkg-query", "-W", "-f=${db:Status-Status}\t${Version}", "--", identifier],
            capture_output=True, text=True, timeout=5,
        )
        lines = result.stdout.strip().splitlines()
        if result.returncode != 0 or len(lines) != 1:
            return None
        state, _, version = lines[0].partition("\t")
        return version if state == "installed" and version else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def apt_update(identifier, report):
    installing = False

    def status(line):
        nonlocal installing
        progress = re.search(r"Progress:\s*\[\s*(\d+)%\]", line)
        if progress or line.startswith(("Preparing to unpack ", "Unpacking ", "Setting up ")):
            if not installing:
                installing = True
                report("download", 100)
            if progress:
                report("install", int(progress[1]))
        elif not installing:
            download = re.match(r"^\s*(\d+)%\s+\[", line)
            if download:
                report("download", int(download[1]))

    # Using stdout as APT::Status-Fd can leave dpkg maintainer scripts with
    # stdout closed. Read APT's normal terminal progress instead.
    before = apt_installed_version(identifier)
    try:
        stream_lines(["pkexec", "apt-get", "-o", "quiet=0", "-o", "Dpkg::Progress-Fancy=0", "-o", "Dpkg::Progress=1",
                      "-o", "Dpkg::Use-Pty=0", "install", "--only-upgrade", "--no-remove", "-y", "--", identifier],
                     status, terminal_output=True)
    except RuntimeError as exc:
        after = apt_installed_version(identifier)
        if before and after and before != after:
            # A transaction can upgrade its requested target and still return
            # an error while configuring another package or an APT hook.
            return UpdateNotice(str(exc))
        raise
    return True


def flatpak_update(identifier, report):
    for phase, flag in (("download", "--no-deploy"), ("install", "--no-pull")):
        def status(line):
            match = re.match(r"^(?:Updating|Installing|Uninstalling)(?: (\d+)/(\d+))?.*?\s(\d{1,3})%", line)
            if match:
                index, total, percent = (int(value or 1) for value in match.groups())
                if 1 <= index <= total and percent <= 100:
                    report(phase, ((index - 1) * 100 + percent) // total)
        report(phase, 0)
        stream_lines(["flatpak", "update", "-y", flag, "--", identifier], status)
        report(phase, 100)
    return True


def snap_update(identifier, report):
    result = subprocess.run(["pkexec", "snap", "refresh", "--no-wait", "--", identifier],
                            capture_output=True, text=True, timeout=300)
    change = result.stdout.strip()
    if result.returncode or not change.isdecimal():
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "snap refresh failed")
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        state = snap_result("changes/" + change)
        tasks = state.get("tasks", [])
        downloads = [t for t in tasks if t["kind"] == "download-snap"]
        install = [t for t in tasks if t["kind"] not in ("download-snap", "prerequisites")]
        if downloads:
            progress = [t.get("progress", {}) for t in downloads]
            total = sum(p.get("total", 0) for p in progress)
            if total:
                report("download", 100 * sum(p.get("done", 0) for p in progress) // total)
        if install and any(t["status"] != "Do" for t in install):
            if not downloads or all(t["status"] == "Done" for t in downloads):
                report("download", 100)
            report("install", 100 * sum(t["status"] == "Done" for t in install) // len(install))
        if any(t["status"] in ("Abort", "Error", "Undo", "Undoing", "Undone") for t in tasks):
            report("error", 0)
        if state.get("ready"):
            if state["status"] != "Done":
                raise RuntimeError(state.get("err") or state["status"])
            return True
        time.sleep(.4)
    raise TimeoutError(f"snap change {change}: monitoring timed out")
