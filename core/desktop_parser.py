"""
.desktop fayllarni o'qish uchun yordamchi modul.
XDG Desktop Entry formatini to'liq INI parseri bilan o'qish muammoli
bo'lishi mumkin (dublikat kalitlar, izohlar), shuning uchun soddaroq
qo'lda parser ishlatamiz.
"""

import os


def parse_desktop_entry(path: str) -> dict:
    """[Desktop Entry] bo'limidagi key=value juftliklarini dict qilib qaytaradi."""
    entry = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            in_section = False
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    in_section = line == "[Desktop Entry]"
                    continue
                if in_section and "=" in line:
                    key, _, value = line.partition("=")
                    key = key.strip()
                    if key not in entry:
                        entry[key] = value.strip()
    except OSError:
        return {}
    return entry


def find_desktop_files(directories: list) -> list:
    """Discover desktop IDs in priority order, including nested XDG entries.

    A hidden user override must still shadow a system entry, so precedence is
    applied before the caller filters Hidden/NoDisplay.
    """
    found = []
    seen_ids = set()
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for root, dirs, files in os.walk(directory, followlinks=False):
            dirs.sort()
            for filename in sorted(files):
                if not filename.endswith(".desktop"):
                    continue
                path = os.path.join(root, filename)
                desktop_id = os.path.relpath(path, directory).replace(os.sep, "-")
                if desktop_id in seen_ids:
                    continue
                seen_ids.add(desktop_id)
                found.append(path)
    return found
