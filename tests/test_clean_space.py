from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.cleaner import cleanup_free_space
from gui.clean_worker import CleanWorker


def test_free_space_counts_each_filesystem_once(tmp_path):
    child = tmp_path / "cache"
    child.mkdir()
    with patch("core.cleaner.os.statvfs", return_value=SimpleNamespace(f_frsize=4096, f_bavail=3)) as measure:
        result = cleanup_free_space([tmp_path, child, child / "missing"])
    assert result == {tmp_path.stat().st_dev: 12288}
    measure.assert_called_once()


@pytest.mark.parametrize(("before", "after", "expected"), [
    ({1:100, 2:200}, {1:120, 2:195}, 15),
    ({1:100}, {1:100}, 0),
    ({1:100}, {1:95}, -5),
    ({1:100}, {2:105}, None),
    (None, {1:105}, None),
])
def test_worker_measures_net_change_even_if_a_step_failed(before, after, expected):
    steps = []
    measurements = []
    worker = CleanWorker(True, False, False, True, False)
    worker.finished_step.connect(lambda success, _: steps.append(success))
    worker.finished_all.connect(measurements.append)
    with patch("gui.clean_worker.cleanup_free_space", side_effect=[before, after]) as read, \
         patch("gui.clean_worker.clean_apt_cache",return_value=(False, "partial")), \
         patch("gui.clean_worker.clean_flatpak_unused",return_value=(True, "done")):
        worker.run()
    assert steps == [False, True]
    assert measurements == [expected]
    assert read.call_count == 2
    paths = read.call_args.args[0]
    assert "/var/cache/apt/archives" in paths and "/var/lib/flatpak" in paths
    assert all("journal" not in str(path) for path in paths)
