from pathlib import Path
import py_compile
from unittest.mock import patch

from core import script_remove, script_residue
from core.scripts import Tool


def setup_script(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    scope = tmp_path / "bin"
    scope.mkdir()
    source = scope / "demo.py"
    source.write_text("print('fixture')\n")
    bytecode = Path(py_compile.compile(str(source), doraise=True))
    tool = Tool("script", source.name, "", source, scope, (), (), 0)
    return tool, source, bytecode


def test_removal_receipt_only_cleans_its_original_python_bytecode(tmp_path, monkeypatch):
    tool, source, bytecode = setup_script(tmp_path, monkeypatch)
    unrelated = bytecode.with_name("other" + bytecode.name[4:])
    unrelated.write_bytes(b"keep")
    config = tmp_path / "settings"
    config.write_text("preserve")
    def uninstall(*args):
        source.unlink()
        return True, ""
    with patch.object(script_remove, "installed_copy", side_effect=[tool, None]), \
         patch.object(script_remove, "operate", side_effect=uninstall):
        assert script_remove.verify_user_remove(tool)[0]
    assert bytecode.exists()
    assert bytecode.parent in script_residue.residue_locations()
    assert script_residue.clean_script_residue() == (1, 0)
    assert not bytecode.exists()
    assert unrelated.read_bytes() == b"keep"
    assert config.read_text() == "preserve"
    assert script_residue.clean_script_residue() == (0, 0)


def test_restored_source_and_changed_bytecode_are_not_cleaned(tmp_path, monkeypatch):
    tool, source, bytecode = setup_script(tmp_path, monkeypatch)
    records = script_residue.capture(tool, [source])
    source.unlink()
    script_residue.remember(records)
    source.write_text("print('reinstalled')\n")
    assert script_residue.clean_script_residue() == (0, 0)
    assert bytecode.exists()
    source.unlink()
    script_residue.remember(records)
    bytecode.write_bytes(b"new content")
    assert script_residue.clean_script_residue() == (0, 0)
    assert bytecode.read_bytes() == b"new content"


def test_symlinked_cache_cannot_target_other_folders(tmp_path, monkeypatch):
    tool, source, bytecode = setup_script(tmp_path, monkeypatch)
    records = script_residue.capture(tool, [source])
    source.unlink()
    script_residue.remember(records)
    relocated = tmp_path / "relocated"
    bytecode.parent.rename(relocated)
    bytecode.parent.symlink_to(relocated, target_is_directory=True)
    removed, _ = script_residue.clean_script_residue()
    assert removed == 0
    assert (relocated / bytecode.name).exists()
