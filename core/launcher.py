"""Launch desktop applications without invoking a shell."""

from __future__ import annotations

import os
import shlex
import subprocess

from core.scanner import App


def _exec_argv(app: App) -> list[str]:
    """Interpret supported desktop field codes for a launch with no files.

    This is deliberately conservative: unknown/deprecated field codes fail
    closed rather than being passed to a shell or silently misinterpreted.
    """
    tokens = shlex.split(app.exec_line, posix=True)
    result = []
    for token in tokens:
        if token in ("%f", "%F", "%u", "%U"):
            continue
        if token == "%i":
            if app.icon:
                result.extend(["--icon", app.icon])
            continue
        out = []
        i = 0
        while i < len(token):
            if token[i] != "%":
                out.append(token[i])
                i += 1
                continue
            if i + 1 == len(token):
                raise ValueError("Noto'g'ri desktop field code")
            code = token[i + 1]
            if code == "%":
                out.append("%")
            elif code == "c":
                out.append(app.name)
            elif code == "k":
                out.append(app.desktop_path)
            else:
                raise ValueError(f"Qo'llab-quvvatlanmagan desktop field code: %{code}")
            i += 2
        value = "".join(out)
        if value:
            result.append(value)
    return result


def launch_app(app: App) -> tuple[bool, str]:
    """Launch via the desktop environment, or a shell-free Exec fallback."""
    if app.desktop_path and os.path.isfile(app.desktop_path):
        # gio takes the actual desktop file, avoiding desktop-ID ambiguity.
        try:
            result = subprocess.run(["gio", "launch", app.desktop_path], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, errors="replace", timeout=10)
            return result.returncode == 0, result.stderr.strip()
        except FileNotFoundError:
            pass
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)

    if not app.exec_line:
        return False, "Ishga tushirish uchun ma'lumot topilmadi"
    try:
        argv = _exec_argv(app)
        if not argv:
            return False, "Ishga tushirish buyrug'i bo'sh"
        subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True, ""
    except (ValueError, OSError) as exc:
        return False, str(exc)
