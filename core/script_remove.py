"""Review and verify removal of exactly the selected installed copy."""
from __future__ import annotations

import csv
import os
import re
import subprocess
from pathlib import Path

from core.command import run_streamed
from core.operation_plan import plan_package_operation
from core.script_residue import capture, remember
from core.scripts import installed_copy, operate, pip_remove_is_scoped
from core.scripts_catalog import APT_NAME, apt_inventory


def apt_purged(identifier):
    if not APT_NAME.fullmatch(identifier):
        return False
    result=subprocess.run(["dpkg-query","-W","-f=${db:Status-Status}","--",identifier],
                          capture_output=True,text=True,timeout=10,env={**os.environ,"LC_ALL":"C"})
    if result.returncode==0:
        return result.stdout.strip()=="not-installed"
    return result.returncode==1 and "no packages found matching" in result.stderr


def verify_apt_purge(tool, approved):
    if tool.source!="APT" or tool.system or not APT_NAME.fullmatch(tool.name):
        return False,"Protected or invalid package"
    live=next((item for item in apt_inventory() if item.key==tool.key),None)
    if live is None or live.system or live.version!=tool.version:
        return False,"The installed APT copy changed. Refresh and retry."
    if approved.action!="purge" or approved.identifier!=tool.name or approved.source!="apt" or approved.error:
        return False,"Missing approved purge plan"
    checked=plan_package_operation("apt","purge",tool.name)
    if checked.error or checked.fingerprint!=approved.fingerprint:
        return False,checked.error or "APT purge plan changed"
    # Unlike apt-get --assume-yes, dpkg targets just this package and
    # refuses to break installed dependencies unless explicitly forced.
    code,detail=run_streamed(["pkexec","dpkg","--purge","--",tool.name],env={**os.environ,"LC_ALL":"C"})
    if code or not apt_purged(tool.name):
        return False,detail or "dpkg did not verify complete purge"
    return True,""


def owned_footprint(tool):
    """Only originally owned files; never delete shared cache or user settings."""
    if tool.source=="pip":
        if not pip_remove_is_scoped(tool):
            raise ValueError("Cannot confirm the pip installation record")
        with (tool.location/"RECORD").open(newline="",encoding="utf-8") as handle:
            return {tool.location,*(tool.location.parent / row[0] for row in csv.reader(handle))}
    if tool.source in ("script","npm"):
        return {tool.location}
    if tool.source in ("pipx","uv"):
        return {tool.location.parent}
    if tool.source=="Cargo":
        return {tool.scope/"bin"/cmd for cmd in tool.commands if Path(cmd).name==cmd}
    if tool.source=="RubyGems":
        roots=(tool.scope/"specifications",tool.scope/"gems")
        versions=set(tool.version.split(", "))
        def matches(path):
            for version in versions:
                prefix=tool.name+"-"+version
                stem=path.stem if path.suffix==".gemspec" else path.name
                if stem==prefix or stem.startswith(prefix+"-"):
                    return True
            return False
        return {path for root in roots for path in root.glob(tool.name+"-*") if matches(path)}
    raise ValueError("Unsupported package manager")


def verify_user_remove(tool):
    if tool.system or tool.source=="APT":
        return False,"System packages are protected"
    live=installed_copy(tool)
    if (live is None or live.version!=tool.version or live.location!=tool.location
            or live.runner!=tool.runner or live.modified!=tool.modified):
        return False,"The installed copy changed. Refresh and retry."
    footprint=owned_footprint(live)
    residue=capture(live,footprint)
    ok,detail=operate(live,"remove")
    if not ok:
        return False,detail
    still=installed_copy(tool)
    if still is None and residue:
        try:
            remember(residue)
        except OSError as exc:
            from core.logger import get_logger
            get_logger().warning("Unable to record verified script residue: %s", exc)
    # A direct npm dependency may disappear from package.json while it is
    # still physically installed because another package needs it.
    leftovers=[p for p in footprint if p.exists() or p.is_symlink()]
    if still or leftovers:
        paths=", ".join(str(p) for p in sorted(leftovers)[:4])
        return False,"The manager finished, but installed files remain."+(" "+paths if paths else "")
    return True,""
