"""Read-only, reviewable plans for package operations.

A plan is a snapshot, not a lock or a guarantee: the package manager remains
responsible for locking and validating the actual transaction.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re
import subprocess
from datetime import datetime, timezone


@dataclass(frozen=True)
class PackagePlan:
    source: str
    action: str
    identifier: str
    summary: str
    known: bool
    fingerprint: str
    error: str = ""
    checked_at: str = ""


def _plan(source: str, action: str, identifier: str, summary: str,
          known: bool, error: str = "") -> PackagePlan:
    digest = hashlib.sha256("\0".join((source, action, identifier, summary, error)).encode()).hexdigest()
    return PackagePlan(source, action, identifier, summary, known, digest, error,
                       datetime.now(timezone.utc).isoformat())


def plan_package_operation(source: str, action: str, identifier: str) -> PackagePlan:
    """Simulate APT operations without privileges; represent other plans as unknown.

    No package is installed, updated, or removed by this function. Consumers
    must not execute if ``error`` is set. For unknown plans a separate explicit
    confirmation is required, and no claim is made about dependencies or rollback.
    """
    source = source.lower()
    if (action not in {"remove", "update", "purge"} or source not in {"apt", "snap", "flatpak"}
            or (action=="purge" and source!="apt")):
        return _plan(source, action, identifier, "", False, "Qo‘llab-quvvatlanmagan amal yoki manba")
    patterns = {
        "apt": r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?",
        "snap": r"[a-z0-9][a-z0-9-]*",
        "flatpak": r"[A-Za-z0-9_][A-Za-z0-9_.-]*",
    }
    if not re.fullmatch(patterns[source], identifier, flags=re.ASCII):
        return _plan(source, action, identifier, "", False, "Noto‘g‘ri paket identifikatori")
    if source != "apt":
        return _plan(source, action, identifier,
                     "Bog‘liqliklar va diskka ta’sirni oldindan aniq hisoblab bo‘lmadi. "
                     "Amal qaytarib bo‘lmasligi mumkin; davom etish alohida tasdiq talab qiladi.", False)
    args = ["apt-get", "-s", "-o", "Debug::NoLocking=1"]
    args += [action] if action in ("remove","purge") else ["install", "--only-upgrade", "--no-remove"]
    args += ["--", identifier]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=45,
                                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _plan(source, action, identifier, "", False, f"Rejani tekshirib bo‘lmadi: {exc}")
    output = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode:
        return _plan(source, action, identifier, output[:20000], False,
                     f"APT rejasini tuzish xatosi (kod {result.returncode})")
    if action in ("remove","purge") and "essential packages will be removed" in output.lower():
        return _plan(source, action, identifier, output[:20000], False,
                     "Muhim tizim paketlarini o‘chirish taqiqlangan")
    if action=="purge":
        entries=re.findall(r"^(Inst|Conf|Remv|Purg)\s+(\S+)",output,re.M)
        targets={identifier}
        if ":" in identifier:
            targets.add(identifier.split(":",1)[0])
        if (not any(op=="Purg" and target in targets for op,target in entries)
                or any(op not in ("Remv","Purg") or target not in targets for op,target in entries)):
            return _plan(source,action,identifier,output[:20000],False,
                         "APT tanlangan paketdan tashqari o‘zgarishlarni talab qilyapti yoki o‘chirish rejasini tasdiqlamadi.")
    # Hash the complete output even if the user-visible log is bounded.
    plan = _plan(source, action, identifier, output[:20000] or "APT o‘zgarish topmadi.", True)
    digest = hashlib.sha256("\0".join((source, action, identifier, output)).encode()).hexdigest()
    return PackagePlan(plan.source, plan.action, plan.identifier, plan.summary, plan.known,
                       digest, plan.error, plan.checked_at)
