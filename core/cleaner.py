"""
Tizimni tozalash operatsiyalarini bajaruvchi modul.
APT keshi, qoldiqlari, Flatpak keraksizlari va systemd loglari uchun.
"""

import os
from pathlib import Path
import subprocess
from typing import Callable
from core.command import run_streamed

def _run_and_stream(cmd: list[str], log_callback: Callable[[str], None] | None = None) -> tuple[bool, str]:
    code, output = run_streamed(cmd, log_callback)
    return (True, "Muvaffaqiyatli yakunlandi.") if code == 0 else (False, output or f"Xatolik ({code})")


def clean_apt_cache(log_callback: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """APT keshini tozalaydi (apt-get clean)."""
    return _run_and_stream(["pkexec", "apt-get", "clean"], log_callback)


def clean_apt_autoremove(log_callback: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Keraksiz bog'liqliklarni o'chiradi (apt-get autoremove -y)."""
    return _run_and_stream(["pkexec", "apt-get", "autoremove", "-y"], log_callback)


def clean_apt_leftovers(log_callback: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """O'chirilgan (rc) paketlar qoldiqlarini tozalaydi (dpkg --purge)."""
    try:
        if log_callback:
            log_callback("Qoldiq konfiguratsiya fayllarini qidirish...\n")
            
        res_list = subprocess.run(
            ["dpkg", "-l"],
            capture_output=True, text=True, timeout=30
        )
        if res_list.returncode != 0:
            if log_callback:
                log_callback("Paketlar ro'yxatini olishda xatolik yuz berdi.\n")
            return False, "Paketlar ro'yxatini olishda xatolik."
        
        leftover_packages = []
        for line in res_list.stdout.splitlines():
            if line.startswith("rc "):
                parts = line.split()
                if len(parts) >= 2:
                    pkg_name = parts[1]
                    # Xavfsizlik: faqat ruxsat berilgan alfanumerik paket nomlarini qabul qilish (shell injection ga qarshi qo'shimcha to'siq)
                    clean_pkg = pkg_name.replace("-", "").replace(".", "").replace("+", "").replace(":", "")
                    if clean_pkg.isalnum():
                        leftover_packages.append(pkg_name)
        
        if not leftover_packages:
            if log_callback:
                log_callback("Qoldiq konfiguratsiya fayllari topilmadi.\n")
            return True, "Qoldiq konfiguratsiya fayllari topilmadi."

        if log_callback:
            log_callback(f"{len(leftover_packages)} ta qoldiq fayl topildi. O'chirilmoqda...\n")

        cmd = ["pkexec", "apt-get", "purge", "-y"] + leftover_packages
        return _run_and_stream(cmd, log_callback)
    except Exception as e:
        if log_callback:
            log_callback(f"Xatolik: {e}\n")
        return False, str(e)


def clean_flatpak_unused(log_callback: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Ishlatilmayotgan Flatpak kutubxonalarini o'chiradi."""
    return _run_and_stream(["flatpak", "uninstall", "--unused", "-y"], log_callback)


def clean_journal_logs(log_callback: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Tizim loglarini oxirgi 3 kunga qisqartiradi."""
    return _run_and_stream(["pkexec", "journalctl", "--vacuum-time=3d"], log_callback)


def cleanup_free_space(paths):
    """Available bytes per affected filesystem, without counting a mount twice."""
    result = {}
    for path in set(paths):
        path = Path(path)
        try:
            # Resolved parent still identifies the volume if a cleanup removes a directory.
            while not path.exists() and path.parent != path:
                path = path.parent
            device = path.stat().st_dev
            if device not in result:
                fs = os.statvfs(path)
                result[device] = fs.f_bavail * (fs.f_frsize or fs.f_bsize)
        except OSError:
            return None
    return result or None
