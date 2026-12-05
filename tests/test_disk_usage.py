import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.disk_usage import folder_bytes, measure_disk, size_bytes
from core.scanner import App
from core.scripts import Tool


def test_source_units_are_interpreted_differently():
    assert size_bytes("2 MB") == 2 * 1024**2
    assert size_bytes("2,5 MB", decimal=True) == 2_500_000
    assert size_bytes("2 MiB", decimal=True) == 2 * 1024**2
    assert size_bytes("—") is None


def test_folder_blocks_dedupe_links_and_do_not_steal_nested_category(tmp_path):
    documents = tmp_path / "Documents"
    downloads = documents / "Downloads"
    downloads.mkdir(parents=True)
    a = documents / "text"
    a.write_bytes(b"a" * 4096)
    os.link(a, documents / "hard-link")
    (documents / "symlink").symlink_to(a)
    env = documents / "myenv"
    env.mkdir()
    (env / "pyvenv.cfg").touch()
    (env / "package").write_bytes(b"x" * 4096)
    b = downloads / "video"
    b.write_bytes(b"b" * 8192)
    groups = {"documents": (documents,), "downloads": (downloads,)}
    values, partial = folder_bytes(groups, tmp_path.stat().st_dev, set())
    assert not partial
    assert values == {"documents": a.stat().st_blocks*512, "downloads": b.stat().st_blocks*512}
    assert folder_bytes(groups, tmp_path.stat().st_dev, set(), limit=1)[1]


def test_breakdown_deduplicates_apt_apps_and_never_exceeds_capacity(tmp_path):
    image = tmp_path / "Downloads/tool.AppImage"
    image.parent.mkdir()
    image.write_bytes(b"x" * 8192)
    app = App("Application", "apt", "example:amd64", "", "", "", size="5 MB")
    img = App("Tool", "appimage", str(image), "", "", "")
    package = Tool("APT", "example", "1", Path("/var/lib/dpkg/status"), Path("/"), (), (), 0, size_bytes=5*1024**2)
    cli = Tool("APT", "cli", "1", Path("/var/lib/dpkg/status"), Path("/"), (), (), 0, size_bytes=1024**2)
    system = Tool("APT", "system", "1", Path("/var/lib/dpkg/status"), Path("/"), (), (), 0, size_bytes=1024**2, system=True)
    volume = SimpleNamespace(f_frsize=4096, f_blocks=4096, f_bfree=1024, f_bavail=768)
    with patch("core.disk_usage.os.statvfs", return_value=volume), \
         patch("core.disk_usage.belongs", return_value=True):
        usage = measure_disk([app, app, img], (), (), [package, cli, system], home=tmp_path)
        oversized = measure_disk([App("Big", "apt", "big", "", "", "", size="9 GB")], (), (), [], home=tmp_path)
    result = dict(usage.segments)
    assert sum(result.values())==usage.total==4096*4096
    assert result["apps"]==5*1024**2 + image.stat().st_blocks*512
    assert result["downloads"]==0
    assert result["scripts"]==1024**2
    assert result["reserved"]==256*4096
    assert result["free"]==768*4096
    assert oversized.partial
    assert sum(dict(oversized.segments).values())==oversized.total
