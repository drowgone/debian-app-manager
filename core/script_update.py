"""Interpret native progress without changing the manager's transaction."""
import re
import os
from pathlib import Path
import subprocess
import tomllib

def python_requirement(tool):
    """Respect supported project constraints; do not bypass a lockfile."""
    root = tool.scope.parent
    if not (tool.scope/"pyvenv.cfg").is_file():
        return tool.name
    if any((root/name).exists() for name in ("uv.lock","poetry.lock","Pipfile.lock","Pipfile","pylock.toml","pdm.lock")):
        raise ValueError("Project lockfile: use the project's package manager")
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    named = canonicalize_name(tool.name)
    lines = []
    seen = set()

    def read_requirements(path, depth=0):
        if depth >= 8 or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Unsupported requirements include")
        if path in seen:
            return
        seen.add(path)
        if path.stat().st_size > 2_000_000:
            raise ValueError("Requirements file too large")
        text = path.read_text().replace("\\\n", "")
        for line in text.splitlines():
            line = re.split(r"\s+#",line.strip(),maxsplit=1)[0]
            if not line or line.startswith("#"):
                continue
            include = re.fullmatch(r"(-r|--requirement|-c|--constraint)[=\s]+([^\s]+)",line)
            if include:
                read_requirements(path.parent/include[2],depth+1)
            elif line.startswith("-") or " --hash" in line:
                raise ValueError("Project uses installer or hash options; use the project installer")
            else:
                lines.append(line)

    if (root/"requirements.txt").is_file():
        read_requirements(root/"requirements.txt")
    config = root/"pyproject.toml"
    if config.is_file():
        if config.is_symlink() or config.stat().st_size > 2_000_000:
            raise ValueError("Could not verify pyproject.toml")
        data = tomllib.loads(config.read_text())
        managers = data.get("tool",{})
        project=data.get("project",{})
        if any(manager in managers for manager in ("poetry","pdm","uv")) or "dependencies" in project.get("dynamic",[]):
            raise ValueError("Project uses its own dependency manager")
        lines.extend(project.get("dependencies",[]))
        for group in project.get("optional-dependencies",{}).values():
            lines.extend(group)
        for group in data.get("dependency-groups",{}).values():
            lines.extend(value for value in group if isinstance(value,str))
    specs = set()
    for line in lines:
        requirement = Requirement(line)
        if canonicalize_name(requirement.name) != named:
            continue
        if requirement.url or requirement.marker:
            raise ValueError("Project uses a URL or conditional requirement; use the project installer")
        if requirement.specifier:
            specs.update(str(item) for item in requirement.specifier)
    if specs:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version
        version=Version(tool.version)
        if not SpecifierSet(",".join(sorted(specs))).contains(version,prereleases=True):
            raise ValueError("The installed version conflicts with the project requirements; use the project installer")
    return tool.name + ",".join(sorted(specs))


class PackageProgress:
    """Parse measured pip artifact bytes and recognizable installation phases."""
    def __init__(self, source, report):
        self.source, self.report = source, report
        self.pending = ""
        self.installing = False
        self.last = None

    def emit(self,phase,value):
        event = (phase,value)
        if event != self.last:
            self.last = event
            self.report(phase,value)

    def line(self,line):
        line = line.strip()
        raw = re.fullmatch(r"Progress ([0-9]{1,18}) of ([0-9]{1,18})",line)
        if self.source=="pip" and raw and not self.installing:
            done,total = map(int,raw.groups())
            if 0 <= done <= total and total:
                self.emit("download",min(99,100*done//total))
            return
        starts = {
            "pip":r"Installing collected packages:|Building wheels for collected packages",
            "npm":r"(?:npm (?:info|verbose) )?run\s+\S+@\S+\s+(?:preinstall|install|postinstall)\b",
            "Cargo":r"Compiling |Installing .* to ",
        }
        prefix = starts.get(self.source)
        if prefix and re.match(prefix,line,re.I) and not self.installing:
            self.installing=True
            self.emit("download",100)
            self.emit("install",None)

    def consume(self,chunk):
        parts = (self.pending+chunk).replace("\r","\n").split("\n")
        self.pending = parts.pop()[-8192:]
        for line in parts:
            self.line(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]","",line))

    def flush(self):
        if self.pending:
            self.line(self.pending)


def origin_path(tool):
    """Find a real installed file or directory, never a command to execute."""
    if tool.source=="APT":
        if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?",tool.name):
            return None
        try:
            proc=subprocess.run(["dpkg-query","-L","--",tool.name],capture_output=True,text=True,timeout=8,
                                env={**os.environ,"LC_ALL":"C"})
        except (OSError,subprocess.SubprocessError):
            return None
        if proc.returncode:
            return None
        paths=[Path(line) for line in proc.stdout.splitlines() if line.startswith("/")]
        executables=[p for p in paths if p.parent in (Path("/usr/bin"),Path("/usr/sbin"),Path("/bin"),Path("/sbin"))
                     and p.is_file() and os.access(p,os.X_OK)]
        docs=[p for p in paths if p.is_dir() and p.parent==Path("/usr/share/doc")]
        owned=[p for p in paths if p.is_file()]
        return next(iter(executables or docs or owned),None)
    if tool.source=="Cargo":
        for cmd in tool.commands:
            path=tool.scope/"bin"/cmd
            if Path(cmd).name==cmd and path.is_file():
                return path
    return tool.location if tool.location.exists() else None


def verify_installed_update(tool,report,replacement=None,*,cancelled=lambda:False):
    from core.scripts import installed_copy, operate
    import hashlib

    def script_hash(path):
        with path.open("rb") as handle:
            return hashlib.file_digest(handle,"sha256").hexdigest()

    report("prepare",None)
    current=installed_copy(tool)
    if current is None or current.version!=tool.version or current.location!=tool.location or current.registry!=tool.registry:
        return "failed","The installed copy was not found or changed. Refresh the inventory and retry."
    if current.runner!=tool.runner:
        return "failed","The package-manager executable changed. Refresh the inventory and retry."
    if tool.source=="script":
        old=script_hash(current.location)
    if cancelled():
        return "skipped",""
    ok,detail=operate(current,"update",replacement,report=report)
    if not ok:
        return "failed",detail
    report("verify",None)
    after=installed_copy(tool)
    if after is None:
        return "failed","The manager exited successfully, but the package was not found in its original environment."
    if tool.source=="script":
        return ("unchanged","") if script_hash(after.location)==old else ("updated","")
    if after.version==current.version:
        return "unchanged",after.version
    return "updated",f"{current.version} → {after.version}"
