"""
Tests for stale-lock recovery and prune interval tracking.

Regression cover for the case where a prune blocked by a stale repository lock
recorded a failed attempt that reset the prune-interval clock, so the repo was
not retried for a full interval and kept reporting the same error.
"""
import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils


def _import_script(name):
    file_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name)
    spec = importlib.util.spec_from_file_location("module.name", file_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


start_backups = _import_script("restic-start-backups.py")


LOCK_ERROR = (
    "unable to create lock in backend: repository is already locked by PID 95576 "
    "on HOSTPC by HOSTPC\\alice (UID 0, GID 0)\n"
    "lock was created at 2026-06-22 06:48:52 (675h16m4.5056299s ago)\n"
    "storage ID 41a73d28\n"
    "the `unlock` command can be used to remove stale locks\n"
)


@pytest.fixture
def status_file(tmp_path, monkeypatch):
    """Point the status file at a temp location for the duration of a test."""
    path = str(tmp_path / "status.json")
    monkeypatch.setattr(utils, "STATUS_FILE", path)
    return path


def write_status(path, prune_entry):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"prune": {"test-repo": prune_entry}}, f)


def iso(delta):
    return (datetime.now(timezone.utc) - delta).isoformat()


class TestIsLockError:
    def test_detects_restic_lock_error(self):
        assert utils.is_lock_error(LOCK_ERROR) is True

    def test_detects_exclusive_lock_error(self):
        assert utils.is_lock_error(
            "repository is already locked exclusively by PID 19209 on HOSTPC by alice"
        ) is True

    def test_ignores_unrelated_errors(self):
        assert utils.is_lock_error("no space left on device") is False
        assert utils.is_lock_error("") is False
        assert utils.is_lock_error(None) is False


class TestPruneStatusTracking:
    def test_success_records_last_success(self, status_file):
        utils.update_prune_status("test-repo", success=True)

        entry = utils._get_prune_entry("test-repo")
        assert entry["success"] is True
        assert entry["last_success"] == entry["last_prune"]

    def test_failure_preserves_previous_success(self, status_file):
        write_status(status_file, {
            "last_prune": iso(timedelta(days=40)),
            "last_success": iso(timedelta(days=40)),
            "success": True,
            "error": None,
        })
        previous_success = utils._get_prune_entry("test-repo")["last_success"]

        utils.update_prune_status("test-repo", success=False, error=LOCK_ERROR)

        entry = utils._get_prune_entry("test-repo")
        assert entry["success"] is False
        assert entry["last_success"] == previous_success
        assert entry["last_prune"] != previous_success

    def test_last_prune_time_ignores_failed_attempt(self, status_file):
        write_status(status_file, {
            "last_prune": iso(timedelta(hours=1)),
            "last_success": None,
            "success": False,
            "error": LOCK_ERROR,
        })

        assert utils.get_last_prune_time("test-repo") is None

    def test_legacy_entry_without_last_success(self, status_file):
        """Status files written before 'last_success' existed still work."""
        write_status(status_file, {
            "last_prune": iso(timedelta(days=1)),
            "success": True,
            "error": None,
        })
        assert utils.get_last_prune_time("test-repo") is not None

        write_status(status_file, {
            "last_prune": iso(timedelta(days=1)),
            "success": False,
            "error": LOCK_ERROR,
        })
        assert utils.get_last_prune_time("test-repo") is None

    def test_missing_entry(self, status_file):
        assert utils.get_last_prune_time("test-repo") is None
        assert utils.get_last_prune_attempt("test-repo") == (None, True)


class TestShouldPrune:
    config = {"name": "test-repo", "prune-interval": "4w"}

    def test_skips_when_recently_pruned(self, status_file):
        write_status(status_file, {
            "last_prune": iso(timedelta(days=2)),
            "last_success": iso(timedelta(days=2)),
            "success": True,
            "error": None,
        })

        should, elapsed, interval = utils.should_prune(self.config)
        assert should is False
        assert interval == 4 * 7 * 24 * 3600

    def test_failed_prune_does_not_reset_interval(self, status_file):
        """The regression: a failed attempt must not buy another 4 weeks."""
        write_status(status_file, {
            "last_prune": iso(timedelta(days=7)),
            "last_success": iso(timedelta(days=40)),
            "success": False,
            "error": LOCK_ERROR,
        })

        should, elapsed, _ = utils.should_prune(self.config)
        assert should is True
        assert elapsed >= 40 * 24 * 3600

    def test_failed_prune_backs_off_before_retry(self, status_file):
        """A prune that just failed is not retried on the very next run."""
        write_status(status_file, {
            "last_prune": iso(timedelta(minutes=15)),
            "last_success": iso(timedelta(days=40)),
            "success": False,
            "error": LOCK_ERROR,
        })

        should, _, _ = utils.should_prune(self.config)
        assert should is False

    def test_never_pruned(self, status_file):
        should, elapsed, _ = utils.should_prune(self.config)
        assert should is True
        assert elapsed is None

    def test_disabled(self, status_file):
        should, elapsed, interval = utils.should_prune(
            {"name": "test-repo", "prune-interval": "never"}
        )
        assert should is False
        assert interval == 0


class TestUnlockRepository:
    def test_runs_plain_unlock(self):
        runner = utils.ResticRunner(skip_config=True)
        runner.run = MagicMock(return_value=(True, "successfully removed 1 locks", "", None))

        success, message = runner.unlock_repository({"name": "test-repo"})

        assert success is True
        assert message == "successfully removed 1 locks"
        args = runner.run.call_args[0][0]
        assert args == ["unlock"]
        # Never remove locks held by a live restic process
        assert "--remove-all" not in args

    def test_reports_failure(self):
        runner = utils.ResticRunner(skip_config=True)
        runner.run = MagicMock(return_value=(False, "", "wrong password", None))

        success, message = runner.unlock_repository({"name": "test-repo"})

        assert success is False
        assert message == "wrong password"


class TestRunWithStaleLockRetry:
    """The unlock-and-retry-once wrapper used for both backup and forget/prune."""

    config = {"name": "test-repo"}

    def test_success_passes_through_without_unlock(self):
        runner = MagicMock()
        runner.run.return_value = (True, "snapshot saved", "", None)

        result = start_backups.run_with_stale_lock_retry(
            runner, ["backup", "src"], self.config
        )

        assert result == (True, "snapshot saved", "", None)
        runner.run.assert_called_once()
        runner.unlock_repository.assert_not_called()

    def test_non_lock_failure_is_not_retried(self):
        runner = MagicMock()
        runner.run.return_value = (False, "", "no space left on device", None)

        success, _, stderr, _ = start_backups.run_with_stale_lock_retry(
            runner, ["backup", "src"], self.config
        )

        assert success is False
        assert stderr == "no space left on device"
        runner.run.assert_called_once()
        runner.unlock_repository.assert_not_called()

    def test_lock_failure_unlocks_and_retries_once(self):
        runner = MagicMock()
        runner.run.side_effect = [
            (False, "", LOCK_ERROR, None),
            (True, "snapshot saved", "", None),
        ]
        runner.unlock_repository.return_value = (True, "successfully removed 1 locks")

        success, stdout, _, _ = start_backups.run_with_stale_lock_retry(
            runner, ["backup", "src"], self.config
        )

        assert success is True
        assert stdout == "snapshot saved"
        assert runner.run.call_count == 2
        runner.unlock_repository.assert_called_once_with(self.config, dry_run=False)
        # Retry re-runs the identical command
        assert runner.run.call_args_list[0][0][0] == runner.run.call_args_list[1][0][0]

    def test_live_lock_not_removable_returns_original_failure(self):
        """Unlock finding nothing stale (e.g. lock is held by a live run):
        the original failure is reported, with no second attempt."""
        runner = MagicMock()
        runner.run.return_value = (False, "", LOCK_ERROR, None)
        runner.unlock_repository.return_value = (False, "repo already locked")

        success, _, stderr, _ = start_backups.run_with_stale_lock_retry(
            runner, ["forget", "--prune"], self.config
        )

        assert success is False
        assert stderr == LOCK_ERROR
        assert runner.run.call_count == 1

    def test_retry_failure_reports_second_error(self):
        runner = MagicMock()
        runner.run.side_effect = [
            (False, "", LOCK_ERROR, None),
            (False, "", "still failing", None),
        ]
        runner.unlock_repository.return_value = (True, "successfully removed 1 locks")

        success, _, stderr, _ = start_backups.run_with_stale_lock_retry(
            runner, ["forget", "--prune"], self.config
        )

        assert success is False
        assert stderr == "still failing"
        assert runner.run.call_count == 2
