#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python="$project_dir/venv/bin/python"
desktop_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

if [[ ! -x "$python" ]]; then
    python3 -m venv "$project_dir/venv"
fi
if ! "$python" -c 'from PySide6.QtWidgets import QApplication; from packaging.requirements import Requirement' 2>/dev/null; then
    "$python" -m pip install -r "$project_dir/requirements.txt"
fi

mkdir -p -- "$desktop_dir"
staged=$(mktemp -d -- "$desktop_dir/.dam-install.XXXXXXXX")
trap 'rm -rf -- "$staged"' EXIT
entry="$staged/debian-app-manager.desktop"
"$python" - "$project_dir" "$entry" <<'PY'
from pathlib import Path
import sys

project = Path(sys.argv[1])

def quote_exec(path):
    value = str(path)
    if "\n" in value or "\r" in value:
        raise ValueError("Loyiha papkasi nomida yangi qator bor.")
    value = "".join("\\" + ch if ch in '\\"$`' else ch for ch in value)
    return '"' + value.replace("\\", "\\\\").replace("%", "%%") + '"'

Path(sys.argv[2]).write_text(f"""[Desktop Entry]
Type=Application
Name=Debian App Manager
Name[uz]=Debian dastur boshqaruvchisi
Name[ru]=Менеджер приложений Debian
Comment=Manage installed applications and startup entries
Comment[uz]=Dasturlar va avtoishga tushish yozuvlarini boshqarish
Exec={quote_exec(project / 'venv/bin/python')} {quote_exec(project / 'main.py')}
Icon=system-software-install
Terminal=false
Categories=Settings;PackageManager;
Keywords=apt;snap;flatpak;appimage;
""", encoding="utf-8")
PY
if command -v desktop-file-validate >/dev/null; then
    desktop-file-validate "$entry"
fi
mv -f -- "$entry" "$desktop_dir/debian-app-manager.desktop"
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$desktop_dir"
fi
echo "Debian App Manager ilovalar menyusiga qo‘shildi."
