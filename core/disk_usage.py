"""Read-only breakdown of the filesystem that contains the home directory."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
from time import monotonic

from core.scanner import apt_app_packages, apt_desktop_packages
from core.scripts import scan
from core.scripts_catalog import apt_inventory, discover_projects
from subprocess import SubprocessError


@dataclass(frozen=True)
class DiskUsage:
    total: int
    segments: tuple[tuple[str, int], ...]
    mount: str
    partial: bool = False


def size_bytes(label, *, decimal=False):
    match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([KMGTPE]?)(i?)B\s*", label, re.I)
    if not match:
        return None
    number, unit, binary = match.groups()
    power = " KMGTPE".index(unit.upper() or " ")
    return int(float(number.replace(",", ".")) * (1000 if decimal and not binary else 1024) ** power)


def belongs(path, device):
    try:
        return bool(path) and Path(path).stat().st_dev == device
    except OSError:
        return False


def folder_groups(home):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
    configured = {}
    try:
        with config.open(encoding="utf-8", errors="replace") as stream:
            for key, path in re.findall(r'^XDG_([A-Z]+)_DIR="([^"\n]+)"\s*$', stream.read(16384), re.M):
                path = Path(re.sub(r"^\$HOME(?=/|$)", lambda _: str(home), path))
                if path != home and path.is_absolute() and path.is_relative_to(home):
                    configured[key] = path
    except OSError:
        pass
    def get(*keys):
        return tuple(configured.get(key, home / key.title()) for key in keys)
    return {
        "downloads": get("DOWNLOAD") if "DOWNLOAD" in configured else (home / "Downloads",),
        "media": get("PICTURES", "MUSIC", "VIDEOS"),
        "documents": get("DOCUMENTS", "DESKTOP"),
        "cache": (Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache"),),
    }


def folder_bytes(groups, device, excluded, *, limit=120_000, seconds=3):
    """Count allocated blocks once, without crossing mounts or following links."""
    amounts = dict.fromkeys(groups, 0)
    seen = set()
    partial = False
    skip = {"node_modules", "site-packages", "dist-packages", ".git", ".venv"}
    # If, e.g., Downloads is inside Documents, don't charge it to both.
    roots = {path for paths in groups.values() for path in paths}
    def walk(path, group, root):
        nonlocal remaining, partial
        remaining -= 1
        if remaining < 0 or monotonic() >= deadline:
            partial = True
            return False
        if path in excluded or (path != root and (path in roots or path.name in skip)):
            return True
        try:
            info = path.lstat()
            if info.st_dev != device:
                return True
            if stat.S_ISDIR(info.st_mode):
                if (path / "pyvenv.cfg").is_file():
                    return True
                with os.scandir(path) as entries:
                    return all(walk(Path(entry.path), group, root) for entry in entries)
            if stat.S_ISREG(info.st_mode):
                identity = (info.st_dev, info.st_ino)
                if identity not in seen:
                    seen.add(identity)
                    amounts[group] += info.st_blocks * 512
        except FileNotFoundError:
            pass
        except OSError:
            partial = True
        return True
    for group, paths in groups.items():
        # A huge Downloads tree should not prevent measuring Media or Cache.
        deadline = monotonic() + seconds / len(groups)
        remaining = max(1, limit // len(groups))
        for path in paths:
            if not walk(path, group, path):
                break
    return amounts, partial


def measure_disk(apps, projects, desktop, tools=None, *, home=None):
    home = (home or Path.home()).resolve()
    device = home.stat().st_dev
    mount = home
    while mount != mount.parent and mount.parent.stat().st_dev == device:
        mount = mount.parent
    volume = os.statvfs(home)
    block = volume.f_frsize or volume.f_bsize
    total = volume.f_blocks * block
    used = max(0, total - volume.f_bfree * block)
    free = min(total - used, max(0, volume.f_bavail * block))
    reserved = total - used - free

    known_apps = set()
    apt_apps = apt_app_packages(apps)
    excluded = set()
    partial = False
    installed = 0
    for app in apps:
        identity = (app.source, app.identifier)
        if identity in known_apps:
            continue
        known_apps.add(identity)
        if app.source == "appimage":
            path = Path(app.identifier)
            if path.is_absolute() and belongs(path, device):
                target = path.resolve()
                if target not in excluded:
                    excluded.update((path, target))
                    try:
                        installed += target.stat().st_blocks * 512
                    except OSError:
                        partial = True
            continue
        if app.source == "flatpak":
            data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
            roots = (data / "flatpak" / "app" / app.identifier,
                     Path("/var/lib/flatpak/app") / app.identifier)
            found = [p for p in roots if p.is_dir()]
            if len(found) != 1:
                partial = True   # Metadata doesn't distinguish duplicate deployments.
                continue
            anchor = found[0]
        else:
            anchor = {"apt": "/usr", "snap": "/var/lib/snapd/snaps"}.get(app.source, app.desktop_path)
        if not belongs(anchor, device):
            continue
        size = size_bytes(app.size, decimal=app.source == "flatpak")
        partial |= size is None
        installed += size or 0

    if tools is None:
        launchers = set(desktop)
        for app in apps:
            try:
                args = shlex.split(app.exec_line)
                if args:
                    path = Path(shutil.which(args[0]) or args[0])
                    if path.is_absolute():
                        launchers.update((str(path), str(path.resolve())))
            except (OSError, ValueError, RuntimeError):
                continue
        try:
            tools, warnings = scan(discover_projects(projects), launchers)
            partial |= bool(warnings)
        except (OSError, ValueError, SubprocessError):
            tools = []
            partial = True
        apt_apps.update(apt_desktop_packages())
        try:
            tools.extend(apt_inventory(headless_only=True))
        except (OSError, ValueError, SubprocessError):
            partial = True
    scripts = 0
    known_tools = set()
    for tool in tools:
        if tool.system or (tool.source == "APT" and tool.name.split(":")[0] in apt_apps):
            continue
        anchor = "/usr" if tool.source == "APT" else tool.location
        if not belongs(anchor, device):
            continue
        identity = (tool.source, tool.name) if tool.source == "APT" else tool.location.resolve()
        if identity in known_tools or identity in excluded:
            continue
        known_tools.add(identity)
        if tool.source != "APT":
            excluded.add(identity.parent if tool.source in ("pipx", "uv") else identity)
        partial |= tool.size_bytes is None
        scripts += tool.size_bytes or 0

    files, incomplete = folder_bytes(folder_groups(home), device, excluded)
    partial |= incomplete
    # Installed sizes can include shared/logical bytes rather than physical blocks.
    # Keep directly measured user files first; never invent negative "Other" space.
    remaining = used
    amounts = {}
    for name, value in (*files.items(), ("apps", installed), ("scripts", scripts)):
        amounts[name] = min(remaining, max(0, value))
        partial |= amounts[name] != value
        remaining -= amounts[name]
    order = ("apps", "scripts", "documents", "downloads", "media", "cache")
    return DiskUsage(total, tuple((key, amounts[key]) for key in order) +
                     (("other", remaining), ("reserved", reserved), ("free", free)), str(mount), partial)
