"""User CLI inventory. Read package metadata without importing installed packages."""
from __future__ import annotations

import configparser
import csv
import json
import os
import re
import shutil
import site
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

from core.command import run_streamed

PY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
JS_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
BOOTSTRAP = {"pip", "setuptools", "wheel", "npm", "corepack", "node", "rustup"}


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def personal(path):
    try:
        return path.resolve().is_relative_to(Path.home().resolve()) and path.stat().st_uid == os.getuid()
    except (OSError, RuntimeError):
        return False


@dataclass(frozen=True)
class Tool:
    source: str
    name: str
    version: str
    location: Path
    scope: Path
    commands: tuple[str, ...]
    requires: tuple[str, ...]
    modified: float
    runner: str = ""
    registry: bool = True
    project_local: bool = False
    options: tuple[str, ...] = ()
    size_bytes: int | None = field(default=None, compare=False)
    description: str = ""
    license: str = ""
    website: str = ""
    system: bool = False

    @property
    def key(self):
        return json.dumps([self.source, str(self.scope), self.name], ensure_ascii=False)


SIZE_ENTRY_LIMIT = 200_000


def installed_bytes(paths, scope, *, recursive=False):
    """Count actual regular-file bytes within scope, not targets of links."""
    seen = set()
    total = count = 0
    measured = False
    root = scope.resolve()
    scoped_parents = {}

    def add(path):
        nonlocal total, count, measured
        count += 1
        if count > SIZE_ENTRY_LIMIT:
            raise OverflowError
        try:
            # Reject intermediate symlinks too; do not measure shared runtimes,
            # global dependencies, or files outside the package's own scope.
            parent = path.parent
            if parent not in scoped_parents:
                scoped_parents[parent] = parent.resolve().is_relative_to(root)
            if not scoped_parents[parent]:
                return
            st = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        measured = True
        identity = (st.st_dev, st.st_ino)
        if identity not in seen:
            seen.add(identity)
            total += st.st_size

    def fail(exc):
        raise exc

    try:
        for path in paths:
            if recursive and not path.is_symlink() and path.is_dir() and path.resolve().is_relative_to(root):
                for directory, dirs, files in os.walk(path, followlinks=False, onerror=fail):
                    count += 1 + len(dirs)
                    if count > SIZE_ENTRY_LIMIT:
                        raise OverflowError
                    for name in files:
                        add(Path(directory) / name)
            else:
                add(path)
    except (OSError, RuntimeError, OverflowError):
        return None
    return total if measured else None


def python_tools(directory, scope, runner):
    if not personal(directory):
        return
    for dist in metadata.distributions(path=[str(directory)]):
        try:
            name = dist.metadata.get("Name", "")
            if not PY_NAME.fullmatch(name) or canonical(name) in BOOTSTRAP:
                continue
            files = dist.files or ()
            record = next((Path(dist.locate_file(f)).parent for f in files
                           if f.name == "METADATA" and f.parent.name.endswith(".dist-info")), None)
            if record is None or not personal(record) or record.parent != directory:
                continue
            entrypoints = tuple(ep.name for ep in dist.entry_points if ep.group == "console_scripts")
            if any(ep.group == "gui_scripts" for ep in dist.entry_points) and not entrypoints:
                continue
            requires = tuple(canonical(m.group()) for r in dist.requires or []
                             if (m := PY_NAME.match(r)))
            yield Tool("pip", name, dist.version, record, scope, entrypoints, requires,
                       record.stat().st_ctime, runner, not dist.read_text("direct_url.json"),
                       size_bytes=installed_bytes((Path(dist.locate_file(f)) for f in files), scope),
                       description=dist.metadata.get("Summary",""), license=dist.metadata.get("License-Expression") or dist.metadata.get("License",""),
                       website=dist.metadata.get("Home-page",""))
        except (OSError, ValueError, TypeError, configparser.Error):
            continue


def npm_tools(prefix, local=False):
    root = prefix / ("node_modules" if local else "lib/node_modules")
    if not personal(root):
        return
    if local:
        names = declared(prefix)["npm"]
        manifests = [root / name / "package.json" for name in names if JS_NAME.fullmatch(name)]
    else:
        manifests = [*root.glob("*/package.json"), *root.glob("@*/*/package.json")]
    for manifest in manifests:
        try:
            if (not personal(manifest) or not manifest.resolve().is_relative_to(root.resolve())
                    or manifest.parent.is_symlink()):
                continue
            data = json.loads(manifest.read_text())
            name = data["name"]
            if not JS_NAME.fullmatch(name) or name in BOOTSTRAP or name != manifest.parent.relative_to(root).as_posix():
                continue
            bins = data.get("bin", {})
            commands = (name.split("/")[-1],) if isinstance(bins, str) else tuple(bins)
            yield Tool("npm", name, data.get("version", ""), manifest, prefix, commands,
                       tuple(data.get("dependencies", {})), manifest.stat().st_ctime,
                       (shutil.which("npm") or "npm") if local else str(prefix / "bin/npm"), project_local=local,
                       size_bytes=installed_bytes((manifest.parent,), manifest.parent, recursive=True),
                       description=str(data.get("description") or ""), license=str(data.get("license") or ""),
                       website=str(data.get("homepage") or ""))
        except (KeyError, OSError, TypeError, ValueError):
            continue


def isolated_tools(manager, root):
    envs = root / "venvs" if manager == "pipx" else root
    if not personal(envs):
        return
    for env in envs.iterdir():
        if not personal(env) or env.is_symlink() or not PY_NAME.fullmatch(env.name):
            continue
        if manager == "pipx":
            receipt = env / "pipx_metadata.json"
            if not receipt.is_file():
                continue
            package = json.loads(receipt.read_text()).get("main_package", {}).get("package", "")
        else:
            receipt = env / "uv-receipt.toml"
            if not receipt.is_file():
                continue
            package = env.name
        for directory in env.glob("lib/python*/site-packages"):
            for item in python_tools(directory, env, ""):
                if canonical(item.name) == canonical(package):
                    yield Tool(manager, env.name, item.version, receipt, root, item.commands, (),
                               receipt.stat().st_ctime, shutil.which(manager) or str(Path.home() / ".local/bin" / manager),
                               registry=item.registry, size_bytes=installed_bytes((env,), env, recursive=True),
                               description=item.description, license=item.license, website=item.website)


def ruby_tools(root):
    if not personal(root):
        return
    packages = {}
    for spec in (root / "specifications").glob("*.gemspec"):
        if not personal(spec):
            continue
        # The stub header is metadata. Never evaluate a gemspec during discovery.
        with spec.open("rb") as stream:
            header = stream.read(2048).decode("utf-8", "replace")
        match = re.search(r"^# stub: ([\w.-]+) ([\w.-]+) ", header, re.M)
        if not match:
            continue
        name, version = match.groups()
        if name in {"bundler", "rubygems-update"} or not PY_NAME.fullmatch(name):
            continue
        base = root / "gems" / spec.stem
        bins = {p.name for folder in ("bin", "exe") for p in (base / folder).glob("*")
                if p.is_file() and (root / "bin" / p.name).is_file()}
        if bins:
            packages.setdefault(name, []).append((version, bins, spec.stat().st_ctime, spec, base))
    for name, versions in packages.items():
        commands = tuple(sorted(set.union(*(v[1] for v in versions))))
        yield Tool("RubyGems", name, ", ".join(sorted(v[0] for v in versions)),
                   root / "specifications", root, commands, (), max(v[2] for v in versions), "gem",
                   size_bytes=installed_bytes((path for v in versions for path in v[3:]), root, recursive=True))


def cargo_tools(root):
    record = root / ".crates2.json"
    if not personal(record):
        return
    for ident, info in json.loads(record.read_text()).get("installs", {}).items():
        parts = ident.split(" ", 2)
        if len(parts) != 3:
            continue
        name, version, origin = parts
        bins = tuple(info.get("bins", ()))
        if name in BOOTSTRAP or not PY_NAME.fullmatch(name) or not bins:
            continue
        binary = root / "bin" / bins[0]
        if not personal(binary):
            continue
        flags = []
        for field, flag in (("all_features", "--all-features"), ("no_default_features", "--no-default-features")):
            if info.get(field):
                flags.append(flag)
        if info.get("features"):
            flags.extend(["--features", ",".join(info["features"])])
        if info.get("target"):
            flags.extend(["--target", info["target"]])
        yield Tool("Cargo", name, version, record, root, bins, (), binary.stat().st_ctime,
                   shutil.which("cargo") or str(root / "bin/cargo"),
                   origin in ("(registry+https://github.com/rust-lang/crates.io-index)",
                              "(sparse+https://index.crates.io/)"), options=tuple(flags),
                   size_bytes=installed_bytes((root / "bin" / cmd for cmd in bins if Path(cmd).name == cmd), root / "bin"))


def shebang(path):
    if path.is_symlink() or not path.is_file() or not personal(path):
        return False
    with path.open("rb") as stream:
        return stream.read(2) == b"#!"


def scan(projects=(), desktop_commands=()):
    home = Path.home()
    tools, warnings = [], []

    def collect(make, *args):
        try:
            tools.extend(make(*args))
        except (ValueError, OSError, TypeError) as exc:
            warnings.append(str(exc))

    user_site = Path(site.getusersitepackages())
    collect(python_tools, user_site, Path(site.getuserbase()), getattr(sys, "_base_executable", sys.executable))
    for project in projects:
        collect(npm_tools, Path(project), True)
        root = Path(project)
        try:
            children = sorted(root.iterdir())
        except OSError:
            children = []
        for env in children[:1000]:
            if (env.is_symlink() or not env.is_dir() or not (env / "pyvenv.cfg").is_file()
                    or env.resolve() == Path(sys.prefix).resolve() or not personal(env)):
                continue
            for directory in env.glob("lib/python*/site-packages"):
                collect(python_tools, directory, env, str(env / "bin/python"))
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    pipx_home = Path(os.environ.get("PIPX_HOME") or data / "pipx")
    uv_home = Path(os.environ.get("UV_TOOL_DIR") or data / "uv/tools")
    collect(isolated_tools, "pipx", pipx_home)
    if "PIPX_HOME" not in os.environ and pipx_home != home / ".local/pipx":
        collect(isolated_tools, "pipx", home / ".local/pipx")
    collect(isolated_tools, "uv", uv_home)
    prefixes = {home / ".local", home / ".npm-global"}
    prefixes.update((home / ".nvm/versions/node").glob("*"))
    npm = shutil.which("npm")
    if npm:
        try:
            result = subprocess.run([npm, "prefix", "-g"], text=True, capture_output=True, timeout=5)
            if result.returncode == 0 and Path(result.stdout.strip()).is_absolute():
                prefixes.add(Path(result.stdout.strip()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(str(exc))
    for prefix in prefixes:
        collect(npm_tools, prefix)
    gem = shutil.which("gem")
    if gem:
        try:
            result = subprocess.run([gem, "environment", "user_gemhome"], text=True,
                                    capture_output=True, timeout=5)
            root = Path(result.stdout.strip())
            if result.returncode == 0 and root.is_absolute():
                collect(ruby_tools, root)
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(str(exc))
    collect(cargo_tools, Path(os.environ.get("CARGO_INSTALL_ROOT") or os.environ.get("CARGO_HOME") or home / ".cargo"))
    managed = {str(t.scope / "bin" / command) for t in tools for command in t.commands}
    # Manager shims may share the user bin directory even with an isolated runtime.
    managed.update(str(home / ".local/bin" / cmd) for t in tools
                   if t.source in ("pipx", "uv") for cmd in t.commands)
    for directory in (home / ".local/bin", home / "bin"):
        if not personal(directory):
            continue
        for path in directory.iterdir():
            try:
                if (str(path) not in managed and path.name not in BOOTSTRAP and
                        os.access(path, os.X_OK) and shebang(path)):
                    file_info = path.stat()
                    tools.append(Tool("script", path.name, "", path, directory, (path.name,), (),
                                      file_info.st_ctime, size_bytes=file_info.st_size))
            except OSError as exc:
                warnings.append(str(exc))
    desktop = set(desktop_commands)
    def is_launcher(tool, command):
        path = tool.scope / ("bin" if tool.source != "script" else "") / command
        try:
            return str(path) in desktop or str(path.resolve()) in desktop
        except (OSError, RuntimeError):
            return str(path) in desktop

    return [t for t in tools if not t.commands or not all(is_launcher(t, cmd) for cmd in t.commands)], warnings


def installed_copy(tool):
    """Re-read only the original package environment, not all user projects."""
    if tool.source == "pip":
        items = python_tools(tool.location.parent,tool.scope,tool.runner)
    elif tool.source == "npm":
        items = npm_tools(tool.scope,tool.project_local)
    elif tool.source in ("pipx","uv"):
        items = isolated_tools(tool.source,tool.scope)
    elif tool.source == "Cargo":
        items = cargo_tools(tool.scope)
    elif tool.source == "RubyGems":
        items = ruby_tools(tool.scope)
    elif tool.source == "script":
        if tool.location.parent != tool.scope or not shebang(tool.location):
            return None
        from dataclasses import replace
        fs = tool.location.stat()
        return replace(tool,modified=fs.st_ctime,size_bytes=fs.st_size)
    else:
        return None
    return next((t for t in items if t.key==tool.key and t.location.parent==tool.location.parent),None)


def declared(project):
    """Return manifest declarations and recorded source paths without executing them."""
    import tomllib
    project = Path(project)
    names = {"pip":set(), "npm":set(), "Cargo":set(), "RubyGems":set()}

    def add(source, values, path):
        for name in values:
            names[source].add(name)
            names.setdefault("@"+source+":"+name,set()).add(str(path))

    def python_names(requirements):
        return [canonical(m.group()) for req in requirements if isinstance(req,str) and (m:=PY_NAME.match(req.strip()))]

    for filename in ("requirements.txt","pyproject.toml","package.json","Cargo.toml","Gemfile","Pipfile"):
        path = project / filename
        if not path.is_file() or path.is_symlink():
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
            text = path.read_text(encoding="utf-8")
            if filename == "package.json":
                data = json.loads(text)
                for field in ("dependencies","devDependencies","optionalDependencies"):
                    add("npm",data.get(field,{}),path)
            elif filename == "Gemfile":
                add("RubyGems",re.findall(r"""^\s*gem\s+["']([\w.-]+)["']""",text,re.M),path)
            elif filename == "requirements.txt":
                add("pip",python_names(text.splitlines()),path)
            else:
                data = tomllib.loads(text)
                if filename == "Cargo.toml":
                    for field in ("dependencies","dev-dependencies","build-dependencies"):
                        add("Cargo",[spec.get("package",name) if isinstance(spec,dict) else name
                                     for name,spec in data.get(field,{}).items()],path)
                elif filename == "Pipfile":
                    for field in ("packages","dev-packages"):
                        add("pip",[canonical(n) for n in data.get(field,{})],path)
                else:
                    spec = data.get("project",{})
                    requirements = list(spec.get("dependencies",[]))
                    for group in spec.get("optional-dependencies",{}).values():
                        requirements.extend(group)
                    add("pip",python_names(requirements),path)
                    poetry = data.get("tool",{}).get("poetry",{}).get("dependencies",{})
                    add("pip",[canonical(n) for n in poetry if n.lower() != "python"],path)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return names


def pip_remove_is_scoped(tool):
    """The installation record must never point beyond the user environment."""
    root = tool.scope.resolve()
    if not tool.location.resolve().is_relative_to(root):
        return False
    record = tool.location / "RECORD"
    try:
        if not personal(record) or record.stat().st_size > 16 * 1024 * 1024:
            return False
        with record.open(newline="", encoding="utf-8") as handle:
            rows = csv.reader(handle)
            checked = False
            for row in rows:
                if not row or not row[0]:
                    return False
                path = tool.location.parent / row[0]
                if not path.resolve().is_relative_to(root):
                    return False
                checked = True
            return checked
    except (OSError, RuntimeError, UnicodeError, csv.Error):
        return False


def operate(tool, action, replacement=None, report=None):
    if action not in ("update", "remove") or tool.system or not personal(tool.location) or not personal(tool.scope):
        return False, str(tool.location)
    if tool.source == "script":
        path = tool.location
        if path.parent not in (Path.home() / "bin", Path.home() / ".local/bin") or not shebang(path):
            return False, str(path)
        if action == "remove":
            path.unlink()
        else:
            if not replacement:
                return False, "No replacement script selected"
            source = Path(replacement)
            if not source.is_file() or source.samefile(path):
                return False, str(source)
            with source.open("rb") as stream:
                if stream.read(2) != b"#!":
                    return False, "Shebang (#!) required"
                stream.seek(0)
                fd, tmp = tempfile.mkstemp(dir=path.parent)
                try:
                    with os.fdopen(fd, "wb") as out:
                        if report is None:
                            shutil.copyfileobj(stream,out)
                        else:
                            total = os.fstat(stream.fileno()).st_size
                            report("download_skipped",None)
                            report("install",0)
                            done,last = 0,0
                            while chunk := stream.read(1024*1024):
                                out.write(chunk)
                                done += len(chunk)
                                percent = min(99,100*done//max(1,total))
                                if percent != last:
                                    report("install",percent)
                                    last=percent
                            out.flush()
                            os.fsync(out.fileno())
                        os.fchmod(out.fileno(), stat.S_IMODE(path.stat().st_mode) & 0o777)
                    os.replace(tmp, path)
                    if report is not None:
                        report("install",100)
                finally:
                    Path(tmp).unlink(missing_ok=True)
        return True, tool.name
    if action == "update" and not tool.registry:
        return False, "No verified registry source"
    env = dict(os.environ)
    if tool.source == "pip":
        if action == "remove" and not pip_remove_is_scoped(tool):
            return False, f"pip RECORD: {tool.location}"
        cmd = [tool.runner, "-m", "pip", "--isolated", "--disable-pip-version-check"]
        check = subprocess.run([*cmd, "show", tool.name], capture_output=True, text=True, timeout=30)
        if check.returncode or f"Location: {tool.location.parent}" not in check.stdout.splitlines():
            return False, check.stderr.strip() or str(tool.location)
        user = tool.scope == Path(site.getuserbase())
        cmd += ["install", "--upgrade"] if action == "update" else ["uninstall", "-y"]
        if user:
            if action == "update":
                cmd.append("--user")
            # PEP 668 also covers the user site on Debian. The location check
            # above establishes which installed distribution pip will target.
            import sysconfig
            if (Path(sysconfig.get_path("stdlib")) / "EXTERNALLY-MANAGED").exists():
                cmd.append("--break-system-packages")
        if action == "update":
            from core.script_update import python_requirement
            target = python_requirement(tool)
            if report is not None:
                help_result = subprocess.run([*cmd[:5],"install","--help"],capture_output=True,text=True,timeout=15)
                if re.search(r"\braw\b",help_result.stdout) and "--progress-bar" in help_result.stdout:
                    cmd += ["--progress-bar","raw"]
            cmd += [target]
        else:
            cmd += [tool.name]
    elif tool.source == "npm":
        runner = tool.runner if Path(tool.runner).is_file() else shutil.which("npm")
        if not runner:
            return False, "npm"
        if not tool.project_local:
            env["PATH"] = str(tool.scope / "bin") + os.pathsep + env.get("PATH", "")
        flags = [] if tool.project_local else ["--global"]
        cmd = [runner, *flags, "--prefix", str(tool.scope)]
        if report is not None and action == "update":
            cmd += ["--loglevel=info"]
        if action == "remove" and tool.project_local:
            cmd += ["--save"]
        cmd += ["update" if action == "update" else "uninstall", "--", tool.name]
    elif tool.source == "RubyGems":
        cmd = [tool.runner, "install" if action == "update" else "uninstall", tool.name,
               "--install-dir", str(tool.scope), "--bindir", str(tool.scope / "bin")]
        cmd += ["--no-document"] if action == "update" else ["--all", "--executables", "--abort-on-dependent"]
    elif tool.source in ("uv", "pipx"):
        env["UV_TOOL_DIR" if tool.source == "uv" else "PIPX_HOME"] = str(tool.scope)
        cmd = [tool.runner] + (["tool"] if tool.source == "uv" else [])
        cmd += ["upgrade" if action == "update" else "uninstall", tool.name]
    elif tool.source == "Cargo":
        cmd = [tool.runner, "install" if action == "update" else "uninstall", "--root", str(tool.scope)]
        if action == "update":
            cmd.extend(tool.options)
        cmd.append(tool.name)
    else:
        return False, tool.source
    if report is not None and action == "update":
        from core.script_update import PackageProgress
        progress = PackageProgress(tool.source,report)
        report("download",None)
        code, output = run_streamed(cmd,progress.consume,env={**env,"LC_ALL":"C"})
        progress.flush()
    else:
        code, output = run_streamed(cmd,env=env)
    return code == 0, output or tool.name
