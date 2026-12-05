"""
AppImage fayllarni boshqarish moduli.

Import qilish, metadata extraction, skanerlash va xavfsiz o'chirish.
AppImage — bu o'z ichiga hamma narsani olib yuruvchi yagona executable fayl.
Bu modul ularni ~/Applications papkasida markazlashtirib boshqaradi.
"""

import os
import shutil
import re
import subprocess
import tempfile
from dataclasses import dataclass

from core.desktop_parser import parse_desktop_entry

# ── Konstantalar ──────────────────────────────────────────────────────────

APPIMAGE_DIR = os.path.expanduser("~/Applications")
DATA_HOME = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
ICON_CACHE_DIR = os.path.join(DATA_HOME, "icons", "appimagekit")
DESKTOP_DIR = os.path.join(DATA_HOME, "applications")


@dataclass
class AppImageApp:
    """Bitta AppImage dasturni ifodalovchi ma'lumot tuzilmasi."""
    name: str
    file_path: str
    desktop_path: str
    icon_path: str | None
    size_bytes: int


def is_appimage_managed(desktop_entry: dict) -> bool:
    """Desktop entry AppImage boshqaruvi ostida ekanligini tekshiradi."""
    return desktop_entry.get("X-AppImage-Managed", "").lower() == "true"


def scan_appimage_folder() -> list[AppImageApp]:
    """
    APPIMAGE_DIR ichidagi barcha .AppImage fayllarni topadi.
    Har biri uchun mos .desktop fayl mavjudligini tekshiradi.
    """
    apps: list[AppImageApp] = []
    if not os.path.isdir(APPIMAGE_DIR):
        return apps

    for filename in os.listdir(APPIMAGE_DIR):
        if not filename.lower().endswith(".appimage"):
            continue
        file_path = os.path.join(APPIMAGE_DIR, filename)
        if not os.path.isfile(file_path):
            continue

        # Hajmni olish
        try:
            size_bytes = os.path.getsize(file_path)
        except OSError:
            size_bytes = 0

        # Mos .desktop faylni qidirish
        base_name = os.path.splitext(filename)[0]
        desktop_name = f"appimage-{base_name}.desktop"
        desktop_path = os.path.join(DESKTOP_DIR, desktop_name)

        # Ikonkani qidirish
        icon_path = None
        if os.path.isdir(ICON_CACHE_DIR):
            for icon_file in os.listdir(ICON_CACHE_DIR):
                if os.path.splitext(icon_file)[0] == base_name:
                    icon_path = os.path.join(ICON_CACHE_DIR, icon_file)
                    break

        apps.append(AppImageApp(
            name=base_name,
            file_path=file_path,
            desktop_path=desktop_path if os.path.isfile(desktop_path) else "",
            icon_path=icon_path,
            size_bytes=size_bytes,
        ))

    return apps


def extract_appimage_metadata(appimage_path: str) -> dict:
    """Read Type 2 metadata as filesystem data, without executing the image."""
    stem = os.path.splitext(os.path.basename(appimage_path))[0]
    metadata = {"Name": stem, "Icon": "application-x-executable", "Comment": ""}
    try:
        with open(appimage_path, "rb") as image:
            header = image.read(4 * 1024 * 1024)
        if header[:4] != b"\x7fELF" or header[8:11] != b"AI\x02":
            return metadata
        offset = header.find(b"hsqs", 11)
        if offset < 0:
            return metadata
        with tempfile.TemporaryDirectory() as directory:
            def read_member(pattern, target, limit):
                with open(target, "wb") as stream:
                    result = subprocess.run(
                        ["prlimit", f"--fsize={limit}", "--", "unsquashfs", "-processors", "1",
                         "-cat", "-offset", str(offset), appimage_path, pattern],
                        stdout=stream, stderr=subprocess.DEVNULL, timeout=10)
                return result.returncode == 0 and 0 < os.path.getsize(target) < limit

            desktop = os.path.join(directory, "metadata")
            if not read_member("*.desktop", desktop, 65536):
                return metadata
            entry = parse_desktop_entry(desktop)
            metadata["Name"] = entry.get("Name") or stem
            metadata["Comment"] = entry.get("Comment", "")
            icon = entry.get("Icon", "")
            if re.fullmatch(r"[\w.-]+", icon) and not icon.startswith("-"):
                metadata["Icon"] = icon
                for extension in (".png", ".svg", ".xpm"):
                    member = icon if icon.endswith(extension) else icon + extension
                    if read_member(member, desktop, 2 * 1024 * 1024):
                        os.makedirs(ICON_CACHE_DIR, exist_ok=True)
                        target = os.path.join(ICON_CACHE_DIR, stem + extension)
                        with open(target, "xb") as output, open(desktop, "rb") as source:
                            shutil.copyfileobj(source, output)
                        metadata["Icon"] = target
                        break
    except (OSError, subprocess.TimeoutExpired):
        pass
    return metadata


def import_appimage(source_path: str) -> tuple[bool, str, AppImageApp | None]:
    """
    AppImage faylni import qiladi:
    1. Faylni ~/Applications ga nusxalaydi
    2. Metadata ni chiqarib oladi
    3. .desktop fayl yaratadi

    Args:
        source_path: Import qilinadigan .AppImage faylning to'liq yo'li.

    Returns:
        (success, message, AppImageApp | None)
    """
    # Manba fayl tekshiruvi
    if not source_path or not os.path.isfile(source_path):
        return False, "Fayl topilmadi yoki yo'l noto'g'ri.", None

    # Symlink tekshiruvi — faqat oddiy fayllar qabul qilinadi
    if os.path.islink(source_path):
        return False, "Xavfsizlik: symlink fayllarni import qilish taqiqlangan.", None

    filename = os.path.basename(source_path)
    if not filename.lower().endswith(".appimage"):
        return False, "Faqat .AppImage fayllarni import qilish mumkin.", None

    if any(ch in filename for ch in '\r\n"\\`$%'):
        return False, "Faylni oddiyroq nom bilan qayta nomlang.", None
    dest_path = os.path.join(APPIMAGE_DIR, filename)
    try:
        os.makedirs(APPIMAGE_DIR, exist_ok=True)
        with open(source_path, "rb") as source, open(dest_path, "xb") as dest:
            try:
                header = source.read(11)
                if header[:4] != b"\x7fELF" or header[8:11] not in (b"AI\x01", b"AI\x02"):
                    raise ValueError("AppImage faylining ichki formati noto‘g‘ri.")
                dest.write(header)
                shutil.copyfileobj(source, dest)
                dest.flush()
                os.fchmod(dest.fileno(), 0o755)
            except (ValueError, OSError):
                os.unlink(dest_path)
                raise
    except FileExistsError:
        return False, f"'{filename}' nomli AppImage allaqachon mavjud.", None
    except (ValueError, OSError) as exc:
        return False, f"Faylni nusxalashda xatolik: {exc}", None

    # Metadata extraction
    metadata = extract_appimage_metadata(dest_path)

    name = metadata.get("Name", os.path.splitext(filename)[0])
    icon = metadata.get("Icon", "application-x-executable")
    comment = metadata.get("Comment", "")

    # .desktop fayl yaratish
    base_name = os.path.splitext(filename)[0]
    desktop_name = f"appimage-{base_name}.desktop"
    desktop_path = os.path.join(DESKTOP_DIR, desktop_name)

    desktop_content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={name}\n"
        f'Exec="{dest_path}" %U\n'
        f"Icon={icon}\n"
        f"Comment={comment}\n"
        "Categories=Utility;\n"
        "X-AppImage-Managed=true\n"
        "Terminal=false\n"
    )

    try:
        os.makedirs(DESKTOP_DIR, exist_ok=True)
        with open(desktop_path, "x", encoding="utf-8") as f:
            f.write(desktop_content)
    except OSError as e:
        os.unlink(dest_path)
        if os.path.dirname(icon) == ICON_CACHE_DIR:
            os.unlink(icon)
        return False, f".desktop fayl yaratishda xatolik: {e}", None

    # Hajmni olish
    try:
        size_bytes = os.path.getsize(dest_path)
    except OSError:
        size_bytes = 0

    icon_path: str | None = icon if icon != "application-x-executable" and os.path.isfile(icon) else None

    app = AppImageApp(
        name=name,
        file_path=dest_path,
        desktop_path=desktop_path,
        icon_path=icon_path,
        size_bytes=size_bytes,
    )

    return True, f"'{name}' muvaffaqiyatli import qilindi!", app


def remove_appimage(app: AppImageApp) -> tuple[bool, str]:
    """
    AppImage dasturni to'liq o'chiradi:
    - .AppImage fayl
    - .desktop fayl
    - Ikonka fayl

    Xavfsizlik: har bir faylning realpath'i tegishli papka ichida
    ekanligini tekshiradi.

    Returns:
        (success, message)
    """
    errors: list[str] = []

    # 1. AppImage faylni o'chirish
    if app.file_path:
        from core.remover import _is_safe_path
        real_file = os.path.realpath(app.file_path)
        if (not app.file_path.lower().endswith(".appimage") or os.path.islink(app.file_path) or
                not (os.path.dirname(real_file) == os.path.realpath(APPIMAGE_DIR) or _is_safe_path(real_file))):
            return (
                False,
                f"Xavfsizlik: '{real_file}' — tizim papkasi yoki ruxsat etilmagan joyda, "
                f"o'chirish rad etildi.",
            )
        try:
            os.remove(app.file_path)
        except FileNotFoundError:
            pass  # Allaqachon o'chirilgan
        except OSError as e:
            return False, f"AppImage faylni o'chirishda xatolik: {e}"

    # 2. .desktop faylni o'chirish
    if app.desktop_path:
        real_desktop = os.path.realpath(app.desktop_path)
        real_desktop_dir = os.path.realpath(DESKTOP_DIR)
        if (real_desktop.startswith(real_desktop_dir + os.sep) and
                not os.path.islink(app.desktop_path) and real_desktop.endswith(".desktop")):
            try:
                os.remove(real_desktop)
            except FileNotFoundError:
                pass
            except OSError as e:
                errors.append(f".desktop faylni o'chirishda xatolik: {e}")

    # 3. Ikonkani o'chirish
    if app.icon_path:
        real_icon = os.path.realpath(app.icon_path)
        real_icon_dir = os.path.realpath(ICON_CACHE_DIR)
        if (os.path.dirname(real_icon) == real_icon_dir and not os.path.islink(app.icon_path) and
                os.path.splitext(os.path.basename(real_icon))[0] == os.path.splitext(os.path.basename(app.file_path))[0]):
            try:
                os.remove(real_icon)
            except FileNotFoundError:
                pass
            except OSError as e:
                errors.append(f"Ikonkani o'chirishda xatolik: {e}")

    if errors:
        return False, "; ".join(errors)

    return True, f"'{app.name}' AppImage to'liq o'chirildi."
