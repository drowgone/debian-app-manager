"""Read-only catalog, cache, update metadata and registered project discovery."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys
from time import monotonic
from urllib.parse import quote, urlsplit
from urllib.request import urlopen, Request

from core.desktop_parser import parse_desktop_entry
from core.scripts import Tool, canonical, scan
from core.updater import check_apt_updates

APT_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?")
MANIFESTS = {"Pipfile", "requirements.txt", "pyproject.toml", "package.json", "Cargo.toml", "Gemfile"}
IGNORE = {".git", ".venv", "venv", "node_modules", "target", "vendor", "dist", "build", "__pycache__"}
SYSTEM = re.compile(r"^(?:linux(?:-|$)|firmware(?:-|$)|kernel(?:-|$)|systemd(?:-|$)|lib|grub(?:-|$)|shim(?:-|$)|initramfs|base-files$|base-passwd$|udev$|init$|busybox$|dpkg$|apt(?:-|$))")
DEPENDENCY = re.compile(r"(?:^|[,|]\s*)([a-z0-9][a-z0-9+.-]*)(?::(?:any|native))?")


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    download_bytes: int | None = None
    size_delta: int | None = None


def positive(value):
    return value if type(value) is int and value >= 0 else None


def checked(command, timeout=15):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        raise OSError((result.stderr or result.stdout)[-600:] or str(result.returncode))
    return result.stdout


GUI_SECTIONS = {"gnome", "kde", "lxde", "lxqt", "x11", "xfce", "graphics", "metapackages"}
GUI_DEPENDENCY = re.compile(
    r"^(?:lib(?:gtk|adwaita|qt[456].*(?:gui|widgets|quick|webengine)|x11|xaw|xcb|wayland-client|fltk|wx|sdl)"
    r"|gir1\.2-(?:gtk|adw)|python3-(?:pyqt|pyside|tk)|tk[0-9.-]*$"
    r"|(?:gnome|kde|xfce4|lxqt)(?:-|$)|.+-(?:gui|gtk|qt)(?:-|$))", re.I
)
GUI_DESCRIPTION = re.compile(
    r"\b(?:graphical|desktop environment|desktop application|GUI|X11 (?:client|application)"
    r"|web(?:-based)? (?:interface|ui)|visuali[sz]er)\b", re.I
)
COMMAND_PATH = re.compile(r"^/(?:usr/)?s?bin/[^/]+$")
SERVICE_PATH = re.compile(r"^/(?:usr/)?lib/systemd/system/[^/]+\.service$")
DESKTOP_ROOTS = ("/usr/share/applications/", "/usr/local/share/applications/", "/etc/xdg/autostart/")
APPSTREAM_ROOTS = ("/usr/share/metainfo/", "/usr/share/appdata/")


def apt_headless(package, section, synopsis, dependencies, optional, *, info_dir=Path("/var/lib/dpkg/info")):
    """Fail closed: Debian has no universal headless flag, so require local evidence."""
    if (section.rsplit("/", 1)[-1].lower() in GUI_SECTIONS
            or GUI_DESCRIPTION.search(synopsis)
            or re.search(r"(?:^|-)(?:gui|gtk[0-9]*|qt[0-9]*)(?:-|$)", package.partition(":")[0])):
        return False
    names = re.findall(r"(?:^|[,|])\s*([a-z0-9][a-z0-9+.-]*)", dependencies)
    if any(GUI_DEPENDENCY.match(name) for name in names):
        return False
    # An explicitly named graphical add-on can make a CLI package open a GUI.
    optional_names = re.findall(r"(?:^|[,|])\s*([a-z0-9][a-z0-9+.-]*)", optional)
    if any(re.search(r"-(?:gui|gtk[0-9]*|qt[0-9]*)(?:-|$)", name) for name in optional_names):
        return False

    try:
        with (info_dir / f"{package}.list").open(encoding="utf-8") as stream:
            file_list = stream.read(2_000_001)
    except (OSError, UnicodeError):
        return False
    if len(file_list) > 2_000_000:
        return False

    evidence = False
    for path in file_list.splitlines():
        if (path.startswith(DESKTOP_ROOTS) and path.endswith(".desktop")):
            entry = parse_desktop_entry(path)
            # NoDisplay, Hidden and missing files are not proof of being headless.
            if entry.get("Type") != "Application" or entry.get("Terminal", "").lower() != "true":
                return False
        if path.startswith(APPSTREAM_ROOTS) and path.endswith(".xml"):
            try:
                with open(path, encoding="utf-8", errors="replace") as stream:
                    snippet = stream.read(8192)
            except OSError:
                return False
            if not re.search(r"""<component\s[^>]*type\s*=\s*["']console-application["']""", snippet):
                return False
        if COMMAND_PATH.fullmatch(path) or SERVICE_PATH.fullmatch(path):
            evidence = True
    return evidence


def apt_inventory(*, headless_only=False):
    manual = set(checked(["apt-mark", "showmanual"]).splitlines())
    names = ("binary:Package", "db:Status-Status", "Version", "Installed-Size", "Essential",
             "Priority", "Homepage", "binary:Synopsis", "Depends", "Pre-Depends", "Package")
    if headless_only:
        names += ("Section", "Recommends", "Suggests")
    fmt = "\\t".join("${" + field + "}" for field in names) + "\\n"
    rows = [line.split("\t") for line in checked(["dpkg-query", "-W", "-f=" + fmt]).splitlines()]
    installed = {row[10] for row in rows if len(row) == len(names) and row[1] == "installed"}
    for parts in rows:
        if len(parts) != len(names):
            continue
        ident, status, version, size, essential, priority, website, description, depends, pre, base = parts[:11]
        if status != "installed" or not APT_NAME.fullmatch(ident):
            continue
        system = essential == "yes" or priority in {"required", "important"} or bool(SYSTEM.match(base))
        if not system and ident not in manual and base not in manual:
            continue
        if headless_only:
            section, recommends, suggests = parts[11:]
            active_suggestions = re.findall(r"(?:^|[,|])\s*([a-z0-9][a-z0-9+.-]*)", suggests)
            optional = ",".join((recommends, *(name for name in active_suggestions if name in installed)))
            if not apt_headless(ident, section, description, depends + "," + pre, optional):
                continue
        yield Tool("APT", ident, version, Path("/var/lib/dpkg/status"), Path("/"), (),
                   tuple(sorted(set(DEPENDENCY.findall(depends + "," + pre)))), 0,
                   size_bytes=int(size)*1024 if size.isdecimal() else None,
                   description=description, website=website, system=system)


def discover_projects(roots):
    found = set()
    visited = 0
    for raw in roots:
        root = Path(raw)
        if not root.is_dir():
            continue
        found.add(str(root))  # keep explicit script-only projects
        if not root.resolve().is_relative_to(Path.home().resolve()):
            continue
        for directory, dirs, files in os.walk(root, followlinks=False):
            visited += 1
            if visited > 4000:
                return sorted(found)
            path = Path(directory)
            if len(path.relative_to(root).parts) >= 4:
                dirs.clear()
            else:
                dirs[:] = sorted(d for d in dirs if d not in IGNORE and not d.startswith("."))
            if MANIFESTS.intersection(files):
                found.add(str(path))
    return sorted(found)


def visible(tool, show_system=False, blacklist=()):
    return (show_system or not tool.system) and not any(
        fnmatchcase(tool.name.casefold(), pattern.strip().casefold())
        or fnmatchcase(f"{tool.source}:{tool.name}".casefold(), pattern.strip().casefold())
        for pattern in blacklist if pattern.strip())


def records(output):
    for record in output.split("\n\n"):
        yield {k:v for line in record.splitlines() if ": " in line
                    for k,v in (line.split(": ",1),) if k in ("Package","Architecture","Version","Size","Installed-Size")}


def apt_metadata(tools):
    result = check_apt_updates()
    if result.status != "ok":
        return {}, [result.detail or result.status]
    pending = {t.name:(result.updates.get(t.name) or result.updates.get(t.name.split(":")[0]), t)
               for t in tools if t.source == "APT"}
    pending = {name:(v,t) for name,(v,t) in pending.items() if v and v != t.version}
    updates = {n:UpdateInfo(v) for n,(v,_) in pending.items()}
    warnings = []
    indexed = {}
    targets = [f"{name}={version}" for name,(version,_) in pending.items()]
    for start in range(0, len(targets), 80):
        try:
            output = checked(["apt-cache","show","--",*targets[start:start+80]])
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(str(exc))
            continue
        for row in records(output):
            name, version = row.get("Package"), row.get("Version")
            if name and version:
                for key in (name, name+":"+row.get("Architecture","")):
                    indexed.setdefault((key,version), row)
    for name,(version,tool) in pending.items():
        row = indexed.get((name,version), {})
        size, installed = row.get("Size",""), row.get("Installed-Size","")
        updates[name] = UpdateInfo(version, int(size) if size.isdecimal() else None,
                                   int(installed)*1024-tool.size_bytes if installed.isdecimal()
                                   and tool.size_bytes is not None else None)
    return {tool.key:updates[tool.name] for _,tool in pending.values()}, warnings


def get_json(url):
    req = Request(url, headers={"Accept":"application/json","User-Agent":"Debian-App-Manager/1"})
    with urlopen(req, timeout=5) as response:
        if urlsplit(response.url).scheme != "https" or urlsplit(response.url).hostname != urlsplit(url).hostname:
            raise OSError("Unexpected registry origin")
        return json.loads(response.read(2_000_001))


def newer(current, candidate):
    try:
        from packaging.version import Version
        return Version(candidate) > Version(current)
    except ImportError:
        if not all(isinstance(v,str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*",v) for v in (current,candidate)):
            return False
        a,b = ([int(n) for n in v.split(".")] for v in (current,candidate))
        width = max(len(a),len(b))
        return b+[0]*(width-len(b)) > a+[0]*(width-len(a))
    except (ValueError, TypeError):
        return False


def npm_download_bytes(url):
    if not isinstance(url,str):
        return None
    origin = urlsplit(url)
    if origin.scheme != "https" or origin.netloc != "registry.npmjs.org":
        return None
    try:
        with urlopen(Request(url,method="HEAD"),timeout=4) as response:
            if urlsplit(response.url).netloc != "registry.npmjs.org":
                return None
            length = response.headers.get("Content-Length","")
            return int(length) if length.isdecimal() and not response.headers.get("Content-Encoding") else None
    except (OSError,ValueError):
        return None


def registry_update(tool):
    name = quote(tool.name, safe="")
    if tool.source in {"pip", "pipx", "uv"}:
        info = get_json(f"https://pypi.org/pypi/{name}/json")
        version = info.get("info",{}).get("version")
        artifacts = [row for row in info.get("urls",[]) if not row.get("yanked")]
        # Only one candidate means there is no wheel/architecture ambiguity.
        size = positive(artifacts[0].get("size")) if len(artifacts) == 1 else None
        return UpdateInfo(version, size) if version else None
    if tool.source == "npm":
        data = get_json(f"https://registry.npmjs.org/{name}/latest")
        version = data.get("version")
        dist = data.get("dist") or {}
        unpacked = positive(dist.get("unpackedSize"))
        return UpdateInfo(version, (positive(dist.get("size")) or npm_download_bytes(dist.get("tarball"))) if newer(tool.version,version) else None,
                          unpacked-tool.size_bytes if unpacked is not None and tool.size_bytes is not None else None
                          ) if version else None
    if tool.source == "Cargo":
        data = get_json(f"https://crates.io/api/v1/crates/{name}")
        version = data.get("crate",{}).get("max_stable_version")
        row = next((v for v in data.get("versions",[]) if v.get("num")==version),{})
        return UpdateInfo(version, positive(row.get("crate_size"))) if version else None
    if tool.source == "RubyGems":
        data = get_json(f"https://rubygems.org/api/v1/gems/{name}.json")
        version = data.get("version")
        return UpdateInfo(version) if version else None
    return None


def check_updates(tools, online=False):
    changes, warnings = apt_metadata(tools) if any(t.source == "APT" for t in tools) else ({}, [])
    if online:
        registry, notices = registry_updates(tools)
        changes.update(registry)
        warnings.extend(notices)
    return changes,warnings


def registry_updates(tools, *, budget=16):
    changes,warnings={},[]
    deadline=monotonic()+budget
    # One lookup per registry/name, not one per installed copy. Bound registry
    # calls during a slow/offline refresh and never send paths or graph data.
    eligible = {}
    for tool in tools:
        if tool.registry and not tool.system and tool.source not in ("APT","script") and not tool.name.startswith("@"):
            eligible.setdefault((tool.source,canonical(tool.name)), []).append(tool)
    def check(siblings):
        newest_test = min(siblings, key=lambda t: t.version)
        try:
            datum = registry_update(newest_test)
            return {t.key:UpdateInfo(datum.version, datum.download_bytes,
                      datum.size_delta + newest_test.size_bytes - t.size_bytes
                      if datum.size_delta is not None and t.size_bytes is not None else None)
                    for t in siblings if datum and all(newer(v,datum.version) for v in t.version.split(", "))}
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return None
    with ThreadPoolExecutor(max_workers=6) as pool:
        groups = list(eligible.values())
        for index in range(0, len(groups), 12):
            if monotonic()>=deadline:
                warnings.append("Registry check reached its time limit")
                break
            page = list(pool.map(check, groups[index:index+12]))
            for result in page:
                if result is not None:
                    changes.update(result)
            if any(result is None for result in page):
                if not warnings:
                    warnings.append("Some registries did not respond")
                if page and all(result is None for result in page):
                    break
    return changes, warnings


def registry_worker():
    incoming=json.load(sys.stdin)
    tools=[]
    for raw in incoming:
        for key in ("location","scope"):
            raw[key]=Path(raw[key])
        tools.append(Tool(**raw))
    changes,warnings=registry_updates(tools)
    json.dump({"changes":{k:asdict(v) for k,v in changes.items()},"warnings":warnings},sys.stdout)


def bounded_registry_check(tools, timeout=24, *, cancelled=None):
    """Cancel a read-only network child without abandoning or killing a Qt thread."""
    is_cancelled = cancelled if cancelled is not None else lambda: False
    if is_cancelled():
        return {}, []
    try:
        payload = json.dumps([asdict(t) for t in tools], default=str)
        command = [sys.executable, "-B", "-c", "from core.scripts_catalog import registry_worker; registry_worker()"]
        deadline = monotonic() + timeout
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, cwd=Path(__file__).resolve().parents[1]) as child:
            try:
                while True:
                    if is_cancelled():
                        return {}, []
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return {}, ["Registry check reached its time limit"]
                    try:
                        stdout, _ = child.communicate(input=payload, timeout=min(.1, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        # communicate() retains pending input internally after a timeout.
                        payload = None
                if is_cancelled():
                    return {}, []
                if child.returncode:
                    return {}, ["Registry process failed"]
                data = json.loads(stdout)
                return {k: UpdateInfo(**v) for k, v in data["changes"].items()}, data["warnings"]
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
    except (OSError, ValueError, TypeError, KeyError):
        return {}, ["Registry process unavailable"]


def cache_path():
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home()/".cache")
    return base/"debian-app-manager"/"scripts-catalog-v1.json"


def read_cache():
    try:
        path = cache_path()
        if path.stat().st_size > 16_000_000:
            return [], {}, {}
        obj = json.loads(path.read_text())
        if obj.get("schema") != 1:
            return [], {}, {}
        found = []
        for raw in obj["tools"]:
            for key in ("location","scope"): raw[key] = Path(raw[key])
            for key in ("commands","requires","options"): raw[key] = tuple(raw[key])
            found.append(Tool(**raw))
        manifests = {p:{source:set(names) for source,names in m.items()} for p,m in obj["manifests"].items()}
        return found, manifests, {k:UpdateInfo(**v) for k,v in obj.get("updates",{}).items()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return [], {}, {}


def write_cache(tools, manifests, updates):
    tmp = None
    try:
        path = cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd,tmp = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd,"w") as out:
            json.dump(dict(schema=1, tools=[asdict(t) for t in tools], manifests=manifests,
                           updates={k:asdict(v) for k,v in updates.items()}),out,
                      default=lambda v:sorted(v) if isinstance(v,set) else str(v))
        os.replace(tmp,path)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
