"""
Fayldan (AppImage, deb, arxivlar) dasturlarni o'rnatish moduli.
"""

import os
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from typing import Callable

from core.command import run_streamed as _run_and_stream


def install_file(
    file_path: str,
    log_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """
    Kengaytmaga qarab faylni o'rnatish jarayonini boshqaradi.

    Qo'llab-quvvatlanadigan formatlar:
    - .AppImage, .appimage -> core.appimage_manager orqali
    - .deb -> pkexec apt-get install --yes
    - .tar.xz, .tar.gz, .zip -> arxivni ochib ichidagi barcha .deb fayllarni o'rnatadi.
    """
    if not os.path.isfile(file_path):
        return False, f"Fayl topilmadi: {file_path}"

    basename = os.path.basename(file_path)
    ext = file_path.lower()

    if ext.endswith(".appimage"):
        if progress_callback:
            progress_callback(f"AppImage import qilinmoqda: {basename}")
        if log_callback:
            log_callback(f"AppImage fayl: {file_path}\n")
        from core.appimage_manager import import_appimage
        success, msg, _ = import_appimage(file_path)
        if log_callback:
            log_callback(f"{msg}\n")
        return success, msg

    if ext.endswith(".deb"):
        if progress_callback:
            progress_callback(f".deb paketi o'rnatilmoqda: {basename}")
        return _install_deb_files([file_path], log_callback, progress_callback)

    if ext.endswith(ARCHIVE_SUFFIXES):
        return _install_from_archive(file_path, log_callback, progress_callback)

    return False, f"Qo'llab-quvvatlanmaydigan fayl formati: {basename}"


def _log(log_callback: Callable[[str], None] | None, text: str) -> None:
    if log_callback:
        log_callback(text)


def _progress(
    progress_callback: Callable[[str], None] | None,
    message: str,
) -> None:
    if progress_callback:
        progress_callback(message)


def _install_deb_files(
    deb_paths: list[str],
    log_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """Bitta yoki bir nechta .deb fayllarni pkexec orqali birdaniga o'rnatadi."""
    if not deb_paths:
        return False, "O'rnatish uchun .deb fayllar berilmadi."

    abs_paths = [os.path.abspath(p) for p in deb_paths]
    for path in abs_paths:
        if not os.path.isfile(path):
            return False, f"Fayl topilmadi: {path}"

        try:
            info = subprocess.run(["dpkg-deb", "--field", path, "Package"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, errors="replace", timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"DEB paketini tekshirishda xatolik: {exc}"
        if info.returncode or not info.stdout.strip():
            return False, f"DEB paketi yaroqsiz: {os.path.basename(path)}\n{info.stderr.strip()}"

    count = len(abs_paths)
    _progress(
        progress_callback,
        f"{count} ta .deb paketi o'rnatilmoqda...",
    )
    for path in abs_paths:
        _log(log_callback, f"  • {os.path.basename(path)}\n")

    cmd = ["pkexec", "apt-get", "install", "--yes", *abs_paths]
    return_code, output = _run_and_stream(cmd, log_callback)

    if return_code == 0:
        msg = f"{count} ta .deb paketi muvaffaqiyatli o'rnatildi."
        _log(log_callback, f"\n✓ {msg}\n")
        return True, msg

    stderr = output.strip()
    if return_code == 126 or "dismissed" in stderr.lower():
        return False, "Foydalanuvchi parolni kiritishni bekor qildi."
    if return_code == -2:
        return False, "O'rnatish jarayoni juda uzoq davom etdi (Timeout)."
    if return_code == -1 and "pkexec" in stderr.lower():
        return False, "pkexec buyrug'i topilmadi. Tizimda polkit o'rnatilganligini tekshiring."
    err_detail = stderr or "Noma'lum xatolik"
    return False, f"O'rnatishda xatolik: {err_detail}"


ARCHIVE_SUFFIXES = (".zip", ".tar", ".tar.xz", ".tar.gz", ".tar.bz2")
_MAX_MEMBERS = 4096
_MAX_PACKAGE = 1024 ** 3
_MAX_TOTAL = 2 * 1024 ** 3


def prepare_archive(archive_path: str, directory: str) -> list[str]:
    """Stage regular .deb files in a private directory for review and install."""
    count = total = 0
    packages = []

    def stage(name, size, is_dir, regular, open_member):
        nonlocal count, total
        count += 1
        total += size
        if count > _MAX_MEMBERS or size > _MAX_PACKAGE or total > _MAX_TOTAL:
            raise ValueError("Arxiv hajmi yoki fayllar soni limitdan oshdi.")
        if os.path.isabs(name) or ".." in name.split("/") or not (regular or is_dir):
            raise ValueError(f"Arxivdagi yo‘l yoki fayl turi ruxsat etilmagan: {name}")
        if is_dir or not name.lower().endswith(".deb"):
            return
        path = os.path.join(directory, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open_member() as source, open(path, "xb") as dest:
            remaining = size
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError(f"Arxivdagi fayl to‘liq emas: {name}")
                dest.write(chunk)
                remaining -= len(chunk)
            if source.read(1):
                raise ValueError(f"Arxivdagi fayl hajmi noto‘g‘ri: {name}")
        packages.append(path)

    if archive_path.lower().endswith(".zip"):
        with zipfile.ZipFile(archive_path) as archive:
            for item in archive.infolist():
                mode = stat.S_IFMT(item.external_attr >> 16)
                stage(item.filename, item.file_size, item.is_dir() and mode in (0, stat.S_IFDIR),
                      mode in (0, stat.S_IFREG), lambda: archive.open(item))
    else:
        with tarfile.open(archive_path, "r|*") as archive:
            for item in archive:
                stage(item.name, item.size, item.isdir(), item.isfile(), lambda: archive.extractfile(item))
    if not packages:
        raise ValueError("Arxiv ichidan hech qanday .deb fayl topilmadi.")
    return sorted(packages)


def _install_from_archive(archive_path, log_callback=None, progress_callback=None):
    _progress(progress_callback, f"Arxiv ochilmoqda: {os.path.basename(archive_path)}")
    try:
        with tempfile.TemporaryDirectory(prefix="dam_archive_") as directory:
            paths = prepare_archive(archive_path, directory)
            return _install_deb_files(paths, log_callback, progress_callback)
    except (ValueError, OSError, RuntimeError, EOFError, tarfile.TarError, zipfile.BadZipFile) as exc:
        return False, f"Arxivni ochishda xatolik: {exc}"
