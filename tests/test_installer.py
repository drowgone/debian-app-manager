import os
import subprocess
import tempfile
from pathlib import Path
import tarfile
import zipfile
from unittest import mock

import pytest

from core.installer import install_file


def _make_dummy_deb(path: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        control = Path(directory, "DEBIAN", "control")
        control.parent.mkdir()
        control.write_text("Package: demo\nVersion: 1\nArchitecture: all\n"
                           "Maintainer: Test <test@example.org>\nDescription: test package\n")
        subprocess.run(["dpkg-deb", "--build", directory, path], check=True, capture_output=True)


def test_install_file_not_found():
    success, message = install_file("/tmp/nonexistent-package.deb")
    assert success is False
    assert "Fayl topilmadi" in message


def test_install_file_unsupported_format(tmp_path):
    bad_file = tmp_path / "package.rpm"
    bad_file.write_text("rpm")
    success, message = install_file(str(bad_file))
    assert success is False
    assert "Qo'llab-quvvatlanmaydigan" in message


def test_install_deb_success(tmp_path):
    deb_file = tmp_path / "app.deb"
    _make_dummy_deb(str(deb_file))

    with mock.patch("core.installer._run_and_stream") as mock_run:
        mock_run.return_value = (0, "")
        success, message = install_file(str(deb_file))

    assert success is True
    assert "1 ta .deb paketi" in message
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert cmd[:4] == ["pkexec", "apt-get", "install", "--yes"]
    assert os.path.abspath(str(deb_file)) in cmd


def test_install_deb_user_cancelled(tmp_path):
    deb_file = tmp_path / "app.deb"
    _make_dummy_deb(str(deb_file))

    with mock.patch("core.installer._run_and_stream") as mock_run:
        mock_run.return_value = (126, "dismissed")
        success, message = install_file(str(deb_file))

    assert success is False
    assert "bekor qildi" in message


def test_install_multiple_debs_single_apt_call(tmp_path):
    deb1 = tmp_path / "app.deb"
    deb2 = tmp_path / "lib-app.deb"
    _make_dummy_deb(str(deb1))
    _make_dummy_deb(str(deb2))

    with mock.patch("core.installer._run_and_stream") as mock_run:
        mock_run.return_value = (0, "")
        from core.installer import _install_deb_files
        success, message = _install_deb_files([str(deb1), str(deb2)])

    assert success is True
    assert "2 ta .deb paketi" in message
    cmd = mock_run.call_args[0][0]
    assert cmd[:4] == ["pkexec", "apt-get", "install", "--yes"]
    assert os.path.abspath(str(deb1)) in cmd
    assert os.path.abspath(str(deb2)) in cmd


def test_install_from_zip_archive(tmp_path):
    deb1 = tmp_path / "pkg1.deb"
    deb2 = tmp_path / "nested" / "pkg2.deb"
    _make_dummy_deb(str(deb1))
    os.makedirs(deb2.parent)
    _make_dummy_deb(str(deb2))

    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(deb1, "pkg1.deb")
        zf.write(deb2, "nested/pkg2.deb")

    with mock.patch("core.installer._install_deb_files") as mock_install:
        mock_install.return_value = (True, "ok")
        success, message = install_file(str(archive))

    assert success is True
    mock_install.assert_called_once()
    installed = mock_install.call_args[0][0]
    assert len(installed) == 2
    assert any(p.endswith("pkg1.deb") for p in installed)
    assert any(p.endswith("pkg2.deb") for p in installed)


def test_install_from_tar_xz_archive(tmp_path):
    deb_file = tmp_path / "app.deb"
    _make_dummy_deb(str(deb_file))

    archive = tmp_path / "bundle.tar.xz"
    with tarfile.open(archive, "w:xz") as tf:
        tf.add(deb_file, arcname="app.deb")

    with mock.patch("core.installer._install_deb_files") as mock_install:
        mock_install.return_value = (True, "ok")
        success, message = install_file(str(archive))

    assert success is True
    installed = mock_install.call_args[0][0]
    assert len(installed) == 1
    assert installed[0].endswith("app.deb")


def test_install_from_tar_gz_archive(tmp_path):
    deb_file = tmp_path / "app.deb"
    _make_dummy_deb(str(deb_file))

    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(deb_file, arcname="packages/app.deb")

    with mock.patch("core.installer._install_deb_files") as mock_install:
        mock_install.return_value = (True, "ok")
        success, message = install_file(str(archive))

    assert success is True
    installed = mock_install.call_args[0][0]
    assert len(installed) == 1


def test_install_archive_without_deb_files(tmp_path):
    archive = tmp_path / "empty.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("readme.txt", "no packages here")

    success, message = install_file(str(archive))
    assert success is False
    assert "hech qanday .deb fayl topilmadi" in message


def test_install_archive_rejects_path_traversal(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.deb", "bad")

    success, message = install_file(str(archive))
    assert success is False
    assert "Arxivni ochishda xatolik" in message


def test_install_appimage_delegates(tmp_path):
    appimage = tmp_path / "Test.AppImage"
    appimage.write_text("appimage")

    with mock.patch("core.appimage_manager.import_appimage") as mock_import:
        mock_import.return_value = (True, "imported", None)
        success, message = install_file(str(appimage))

    assert success is True
    assert message == "imported"
    mock_import.assert_called_once_with(str(appimage))


def test_install_file_emits_progress_callbacks(tmp_path):
    deb_file = tmp_path / "app.deb"
    _make_dummy_deb(str(deb_file))
    progress_messages: list[str] = []
    log_messages: list[str] = []

    with mock.patch("core.installer._run_and_stream") as mock_run:
        mock_run.return_value = (0, "")
        install_file(
            str(deb_file),
            log_callback=log_messages.append,
            progress_callback=progress_messages.append,
        )

    assert any(".deb paketi o'rnatilmoqda" in msg for msg in progress_messages)
    assert any("app.deb" in msg for msg in log_messages)


def test_stream_deadline_includes_silent_process():
    import sys
    from core.command import run_streamed

    chunks = []
    code, _ = run_streamed([sys.executable, "-c", "import time;print('ready', flush=True);time.sleep(5)"],
                           chunks.append, timeout=0.5)
    assert code == -2
    assert "ready\n" in chunks


def test_invalid_deb_fails_before_authorization(tmp_path):
    path = tmp_path / "wrong.deb"
    path.write_text("not a Debian package")
    with mock.patch("core.installer._run_and_stream") as privileged:
        ok, message = install_file(str(path))
    assert not ok and "wrong.deb" in message
    privileged.assert_not_called()
