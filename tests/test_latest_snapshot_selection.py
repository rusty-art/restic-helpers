"""`restic snapshots --latest 1` returns one snapshot PER PATH/HOST GROUP.

Taking snapshots[0] therefore picks an arbitrary group, not the newest
snapshot. Latent until a repo has more than one path-set; hit for real on
2026-09-04 after dotfile sources were added to the WSL jobs, when the health
check reported "backup 1d 9h ago" for a repo whose newest snapshot was 15
minutes old.
"""
import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils

# Deliberately NOT in chronological order - restic groups by path-set.
GROUPED = [
    {"short_id": "old11111", "id": "old11111aaa", "time": "2026-09-03T14:21:00.123456789+10:00",
     "paths": ["/home/alice/projects"]},
    {"short_id": "mid22222", "id": "mid22222bbb", "time": "2026-09-03T15:05:00+10:00",
     "paths": ["/home/alice/projects", "/home/alice/.bashrc"]},
    {"short_id": "new33333", "id": "new33333ccc", "time": "2026-09-04T23:34:00Z",
     "paths": ["/home/alice/projects", "/home/alice/.bashrc", "/home/alice/.ssh"]},
]


class TestNewestSnapshot:

    def test_picks_newest_not_first(self):
        assert utils.newest_snapshot(GROUPED)["short_id"] == "new33333"

    def test_single_snapshot(self):
        assert utils.newest_snapshot([GROUPED[0]])["short_id"] == "old11111"

    def test_empty_or_none(self):
        assert utils.newest_snapshot([]) is None
        assert utils.newest_snapshot(None) is None

    def test_ignores_unparsable_times_but_keeps_valid_ones(self):
        snaps = [{"short_id": "bad00000", "time": "not-a-time"}, GROUPED[2]]
        assert utils.newest_snapshot(snaps)["short_id"] == "new33333"

    def test_all_unparsable_returns_first(self):
        snaps = [{"short_id": "bad00000", "time": "nope"}, {"short_id": "bad11111", "time": ""}]
        assert utils.newest_snapshot(snaps)["short_id"] == "bad00000"

    def test_handles_nanosecond_precision(self):
        """restic emits 9 fractional digits; fromisoformat only takes 6."""
        assert utils.parse_snapshot_time("2026-09-03T14:21:00.123456789+10:00") is not None


class TestGetLatestSnapshotTime:
    """utils.get_latest_snapshot_time() must return the newest across groups."""

    def _runner(self, payload):
        runner = MagicMock()
        runner.run.return_value = (True, json.dumps(payload), "", None)
        return runner

    def test_returns_newest_across_path_groups(self):
        result = utils.get_latest_snapshot_time(self._runner(GROUPED), {"name": "r", "repo": "x"})
        assert result == datetime(2026, 9, 4, 23, 34, tzinfo=timezone.utc)

    def test_no_snapshots(self):
        assert utils.get_latest_snapshot_time(self._runner([]), {"name": "r", "repo": "x"}) is None
