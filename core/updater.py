"""Read update availability and request per-source updates.

Legacy dict/bool functions are kept for the existing GUI; the detailed read
API distinguishes missing tools, failed commands and timeouts from no updates.
"""
from __future__ import annotations

from core.update_progress import apt_update, flatpak_update, snap_update, snap_result

import http.client
import os
import re
import subprocess
from dataclasses import dataclass, field


@dataclass
class UpdateResult:
    source: str
    status: str  # ok | unavailable | timeout | error
    updates: dict[str, str] = field(default_factory=dict)
    detail: str = ""
    sizes: dict[str, str] = field(default_factory=dict)


def _run_check(source: str, command: list[str]) -> tuple[UpdateResult, str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15,
                                env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError:
        return UpdateResult(source, "unavailable", detail=f"{command[0]} topilmadi"), ""
    except subprocess.TimeoutExpired:
        return UpdateResult(source, "timeout", detail="Tekshirish vaqti tugadi"), ""
    except OSError as exc:
        return UpdateResult(source, "error", detail=str(exc)), ""
    if result.returncode != 0:
        return UpdateResult(source, "error", detail=(result.stderr or result.stdout or "Buyruq bajarilmadi").strip()), ""
    return UpdateResult(source, "ok"), result.stdout


def display_size(value):
    size = int(value)
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB"):
        size /= 1024
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"


def apt_sizes(updates):
    if not updates:
        return {}
    candidates = [f"{name}={version}" for name, version in updates.items()]
    _, output = _run_check("apt", ["apt-cache", "show", "--", *candidates])
    sizes = {}
    for record in output.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in record.splitlines()
                      if line.startswith(("Package: ", "Architecture: ", "Version: ", "Size: ")))
        name = fields.get("Package", "")
        for key in (name, name + ":" + fields.get("Architecture", "")):
            if key in updates and updates[key] == fields.get("Version") and fields.get("Size", "").isdigit():
                sizes[key] = display_size(fields["Size"])
    return sizes


def check_apt_updates() -> UpdateResult:
    result, output = _run_check("apt", ["apt", "list", "--upgradable"])
    if result.status != "ok":
        return result
    for line in output.splitlines():
        # apt output is forced to C locale and parsed once: no per-package CLI.
        if "/" in line and "[upgradable from:" in line:
            fields = line.split()
            if len(fields) >= 2:
                result.updates[fields[0].split("/", 1)[0]] = fields[1]
    result.sizes = apt_sizes(result.updates)
    return result


def check_snap_updates() -> UpdateResult:
    result, output = _run_check("snap", ["snap", "refresh", "--list"])
    # snapd can report an empty result with a non-zero status.
    if result.status == "error" and "all snaps up to date" in result.detail.lower():
        return UpdateResult("snap", "ok")
    if result.status != "ok":
        return result
    for line in output.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2:
            result.updates[fields[0]] = fields[1]
    if result.updates:
        try:
            for item in snap_result("find?select=refresh"):
                name = item.get("name")
                size = item.get("download-size")
                if name in result.updates and item.get("version") == result.updates[name] and isinstance(size, int):
                    result.sizes[name] = display_size(size)
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            pass
    return result


def check_flatpak_updates() -> UpdateResult:
    result, output = _run_check("flatpak", ["flatpak", "remote-ls", "--updates", "--app", "--columns=application,version,download-size"])
    if result.status != "ok":
        return result
    for line in output.splitlines():
        fields = line.split("\t")
        if re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+", fields[0].strip()):
            result.updates[fields[0].strip()] = fields[1].strip() if len(fields) > 1 else ""
            if len(fields) > 2:
                result.sizes[fields[0].strip()] = fields[2].strip()
    return result


def get_apt_updates() -> dict[str, str]:
    return check_apt_updates().updates


def get_snap_updates() -> dict[str, str]:
    return check_snap_updates().updates


def get_flatpak_updates() -> dict[str, str]:
    return check_flatpak_updates().updates


def _update(command, identifier, pattern, adapter, report):
    if not re.fullmatch(pattern, identifier, flags=re.ASCII):
        return False
    if report is not None:
        return adapter(identifier, report)
    try:
        return subprocess.run([*command, identifier], capture_output=True, timeout=300).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def update_apt_package(package_name: str, report=None) -> bool:
    return _update(["pkexec", "apt-get", "install", "--only-upgrade", "--no-remove", "-y", "--"], package_name,
                   r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?", apt_update, report)


def update_snap_package(snap_name: str, report=None) -> bool:
    return _update(["pkexec", "snap", "refresh", "--"], snap_name,
                   r"[a-z0-9][a-z0-9-]*", snap_update, report)


def update_flatpak_app(app_id: str, report=None) -> bool:
    return _update(["flatpak", "update", "--noninteractive", "-y", "--"], app_id,
                   r"[A-Za-z0-9_][A-Za-z0-9_.-]*", flatpak_update, report)
