"""Tests for multi-source backup behavior.

These tests verify:
1. Multiple sources create ONE snapshot (not N snapshots)
2. Status tracking is per-repo (not per-source)
3. Interval checks use per-repo timing
4. Change detection: if ANY source changed, backup ALL sources
5. After backup, clear change flags for ALL sources
"""

import pytest
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock
from dataclasses import dataclass

# Import modules under test
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils


class TestStatusFileStructure:
    """Tests for correct status file key structure."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_backup_status_keyed_by_repo_not_source(self, temp_status_file):
        """Backup status should be keyed by repo name only, not repo:source."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # After backup, status should be stored under repo name
            utils.update_backup_status(
                repo_name="my-repo",
                success=True,
                snapshot_id="abc123"
            )

            status = utils._load_status_file()

            # CORRECT: keyed by repo name
            assert "my-repo" in status.get("backup", {})

            # WRONG: should NOT have repo:source keys for backup status
            for key in status.get("backup", {}).keys():
                assert ":" not in key, f"Backup status should not have source in key: {key}"

    def test_change_checks_keyed_by_repo_and_source(self, temp_status_file):
        """Change detection should be keyed by repo:source (granular per-source)."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            utils.update_source_check("my-repo", "/path/to/source1", has_changes=True)
            utils.update_source_check("my-repo", "/path/to/source2", has_changes=False)

            status = utils._load_status_file()
            change_checks = status.get("change_checks", {})

            # Change checks ARE per-source
            assert "my-repo:/path/to/source1" in change_checks
            assert "my-repo:/path/to/source2" in change_checks
            assert change_checks["my-repo:/path/to/source1"]["has_changes"] is True
            assert change_checks["my-repo:/path/to/source2"]["has_changes"] is False


class TestMultiSourceChangeDetection:
    """Tests for change detection across multiple sources."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_has_any_source_changes_true_if_one_changed(self, temp_status_file):
        """If ANY source has FRESH has_changes=True, returns True."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # last_backup at 09:00, checks at 10:00 = FRESH (check after backup)
            status = {
                "backup": {
                    "my-repo": {"last_backup": "2024-01-01T09:00:00+00:00"}
                },
                "change_checks": {
                    "my-repo:/source1": {"has_changes": False, "last_check": "2024-01-01T10:00:00+00:00"},
                    "my-repo:/source2": {"has_changes": True, "last_check": "2024-01-01T10:00:00+00:00"},
                    "my-repo:/source3": {"has_changes": False, "last_check": "2024-01-01T10:00:00+00:00"},
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/source1", "/source2", "/source3"]
            assert utils.has_any_source_changes("my-repo", sources) is True

    def test_has_any_source_changes_false_if_none_changed(self, temp_status_file):
        """If NO source has changes, has_any_source_changes returns False."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            status = {
                "change_checks": {
                    "my-repo:/source1": {"has_changes": False, "last_check": "2024-01-01T10:00:00Z"},
                    "my-repo:/source2": {"has_changes": False, "last_check": "2024-01-01T10:00:00Z"},
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/source1", "/source2"]
            assert utils.has_any_source_changes("my-repo", sources) is False

    def test_get_sources_needing_check_only_skips_fresh_has_changes_true(self, temp_status_file):
        """Only skip sources with FRESH has_changes=True (we know changes exist).

        Fresh has_changes=False still needs checking - files might have changed
        since last_check!
        """
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # last_backup at 09:00, checks at 10:00 = FRESH
            status = {
                "backup": {
                    "my-repo": {"last_backup": "2024-01-01T09:00:00+00:00"}
                },
                "change_checks": {
                    "my-repo:/source1": {"has_changes": True, "last_check": "2024-01-01T10:00:00+00:00"},
                    "my-repo:/source2": {"has_changes": False, "last_check": "2024-01-01T10:00:00+00:00"},
                    # source3 not in status - needs check
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/source1", "/source2", "/source3"]
            need_check = utils.get_sources_needing_check("my-repo", sources)

            # source1 has fresh has_changes=True - SKIP (we already know changes exist)
            # source2 has fresh has_changes=False - NEED CHECK (files might have changed since)
            # source3 not tracked - NEED CHECK
            assert "/source1" not in need_check
            assert "/source2" in need_check  # Changed! Fresh no_changes still needs check
            assert "/source3" in need_check

    def test_clear_change_flags_clears_all_sources(self, temp_status_file):
        """After successful backup, clear has_changes for ALL sources."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            status = {
                "change_checks": {
                    "my-repo:/source1": {"has_changes": True, "last_check": "2024-01-01T10:00:00Z"},
                    "my-repo:/source2": {"has_changes": True, "last_check": "2024-01-01T10:00:00Z"},
                    "my-repo:/source3": {"has_changes": False, "last_check": "2024-01-01T10:00:00Z"},
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/source1", "/source2", "/source3"]
            utils.clear_change_flags("my-repo", sources)

            status = utils._load_status_file()
            for source in sources:
                key = f"my-repo:{source}"
                assert status["change_checks"][key]["has_changes"] is False

    def test_get_sources_needing_check_skips_fresh_has_changes_true(self, temp_status_file):
        """Skip dry-run only when we KNOW changes exist (fresh has_changes=True).

        This avoids redundant dry-runs when we detected changes but backup
        hasn't run yet (e.g., backup failed, or still processing).
        """
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # Last backup was at 10:00
            # At 10:30 we detected changes (backup failed or pending)
            status = {
                "backup": {
                    "my-repo": {
                        "last_backup": "2024-01-01T10:00:00+00:00",
                        "last_backup_success": True
                    }
                },
                "change_checks": {
                    "my-repo:/source1": {
                        "has_changes": True,  # We know changes exist!
                        "last_check": "2024-01-01T10:30:00+00:00"
                    },
                    "my-repo:/source2": {
                        "has_changes": False,  # No changes at 10:30, but might have changed since
                        "last_check": "2024-01-01T10:30:00+00:00"
                    },
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/source1", "/source2"]
            need_check = utils.get_sources_needing_check("my-repo", sources)

            # source1: fresh has_changes=True - SKIP (we know changes exist)
            # source2: fresh has_changes=False - NEED CHECK (files might have changed since 10:30)
            assert "/source1" not in need_check
            assert "/source2" in need_check

    def test_get_sources_needing_check_rechecks_stale_has_changes_true(self, temp_status_file):
        """Stale has_changes=True should trigger re-check (data is outdated).

        If last_check < last_backup, the has_changes value is meaningless
        because a backup happened after the check.
        """
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # Last backup was at 10:00
            # Last check was at 09:00 (STALE - before backup)
            status = {
                "backup": {
                    "my-repo": {
                        "last_backup": "2024-01-01T10:00:00+00:00",
                        "last_backup_success": True
                    }
                },
                "change_checks": {
                    "my-repo:/source1": {
                        "has_changes": True,  # Stale! Backup happened after this check
                        "last_check": "2024-01-01T09:00:00+00:00"
                    },
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/source1"]
            need_check = utils.get_sources_needing_check("my-repo", sources)

            # Stale data - can't trust it, need to re-check
            assert need_check == ["/source1"]


class TestIntervalCheckPerRepo:
    """Tests for interval checking at repo level (not per-source)."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_should_backup_uses_repo_last_backup(self, temp_status_file):
        """Interval check uses per-repo last_backup, not per-source."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            five_min_ago = (now - timedelta(minutes=5)).isoformat()

            status = {
                "backup": {
                    "my-repo": {"last_backup": five_min_ago}  # Per-repo
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            # 15 min interval, only 5 min elapsed -> should NOT backup
            should_run, elapsed = utils.should_backup("my-repo", interval_seconds=15*60)

            assert should_run is False
            assert 4*60 <= elapsed <= 6*60  # ~5 minutes

    def test_should_backup_considers_no_change_checks(self, temp_status_file):
        """If we checked and found no changes, that counts as 'handled'."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            thirty_min_ago = (now - timedelta(minutes=30)).isoformat()
            five_min_ago = (now - timedelta(minutes=5)).isoformat()

            status = {
                "backup": {
                    "my-repo": {"last_backup": thirty_min_ago}  # Old backup
                },
                "change_checks": {
                    # Recent check found no changes
                    "my-repo:/source1": {"has_changes": False, "last_check": five_min_ago}
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            # 15 min interval
            # last_backup was 30 min ago (would trigger backup)
            # BUT last_check was 5 min ago with no changes (should skip)
            should_run, elapsed = utils.should_backup("my-repo", interval_seconds=15*60)

            assert should_run is False  # Recent no-change check counts
            assert elapsed < 10*60  # ~5 minutes, not 30

    def test_should_backup_ignores_checks_with_changes(self, temp_status_file):
        """Checks that found changes don't count as 'handled' - we need to backup."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            thirty_min_ago = (now - timedelta(minutes=30)).isoformat()
            five_min_ago = (now - timedelta(minutes=5)).isoformat()

            status = {
                "backup": {
                    "my-repo": {"last_backup": thirty_min_ago}
                },
                "change_checks": {
                    # Recent check FOUND changes - doesn't count as handled
                    "my-repo:/source1": {"has_changes": True, "last_check": five_min_ago}
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            # 15 min interval, 30 min since backup, changes pending
            should_run, elapsed = utils.should_backup("my-repo", interval_seconds=15*60)

            assert should_run is True  # Changes pending, need to backup
            assert elapsed >= 29*60  # ~30 minutes since last actual backup


class TestSingleVsMultipleSourceBehavior:
    """Tests comparing single-source vs multi-source behavior."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_single_source_repo_works_correctly(self, temp_status_file):
        """Single-source repos should work identically to multi-source."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            status = {
                "backup": {
                    "single-source-repo": {"last_backup": now.isoformat()}
                },
                "change_checks": {
                    "single-source-repo:/only-source": {"has_changes": False, "last_check": now.isoformat()}
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            # Single source behaves same as multi-source
            assert utils.has_any_source_changes("single-source-repo", ["/only-source"]) is False
            assert utils.get_sources_needing_check("single-source-repo", ["/only-source"]) == ["/only-source"]

    def test_multi_source_one_changed_triggers_full_backup(self, temp_status_file):
        """If source2 of 3 changed, we backup ALL sources together."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # Need backup status so checks are "fresh"
            status = {
                "backup": {
                    "multi-repo": {"last_backup": "2024-01-01T09:00:00+00:00"}
                },
                "change_checks": {
                    "multi-repo:/src1": {"has_changes": False, "last_check": "2024-01-01T10:00:00+00:00"},
                    "multi-repo:/src2": {"has_changes": True, "last_check": "2024-01-01T10:00:00+00:00"},  # Only this one changed
                    "multi-repo:/src3": {"has_changes": False, "last_check": "2024-01-01T10:00:00+00:00"},
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            sources = ["/src1", "/src2", "/src3"]

            # Should detect that backup is needed (src2 has fresh has_changes=True)
            assert utils.has_any_source_changes("multi-repo", sources) is True

            # After backup, ALL sources should have changes cleared
            utils.clear_change_flags("multi-repo", sources)

            status = utils._load_status_file()
            for src in sources:
                assert status["change_checks"][f"multi-repo:{src}"]["has_changes"] is False


class TestBuildBackupCommand:
    """Tests for build_backup_command with multiple sources."""

    def test_build_command_includes_all_sources(self):
        """Command should include ALL sources in one command."""
        # Import the module
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "backup_script",
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "restic-start-backups.py")
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        repo_config = {
            "name": "test-repo",
            "repo": "/backup/repo",
            "sources": ["/source1", "/source2", "/source3"],
            "exclude": ["*.tmp"],
        }

        # After refactor, this should accept list of sources
        cmd = module.build_backup_command(repo_config, repo_config["sources"])

        # Command should be: ["backup", "/source1", "/source2", "/source3", "--exclude", "*.tmp"]
        assert cmd[0] == "backup"
        assert "/source1" in cmd
        assert "/source2" in cmd
        assert "/source3" in cmd

        # All sources should appear BEFORE options
        backup_idx = cmd.index("backup")
        exclude_idx = cmd.index("--exclude")
        for src in ["/source1", "/source2", "/source3"]:
            src_idx = cmd.index(src)
            assert backup_idx < src_idx < exclude_idx


class TestIntervalAndCheckTimeCombinations:
    """Tests for various combinations of interval, backup time, and check time."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    @pytest.mark.parametrize("interval_min,backup_min_ago,check_min_ago,check_has_changes,expected_should_backup", [
        # interval, backup_ago, check_ago, has_changes, should_run
        (15, 5, None, None, False),      # Recent backup, no check -> skip
        (15, 30, None, None, True),      # Old backup, no check -> run
        (15, 30, 5, False, False),       # Old backup, recent no-change check -> skip
        (15, 30, 5, True, True),         # Old backup, recent change found -> run
        (15, 30, 20, False, True),       # Old backup, old no-change check -> run
        (15, None, 5, False, False),     # Never backed up, recent no-change check -> skip
        (15, None, None, None, True),    # Never backed up, no check -> run
        (0, 5, None, None, True),        # No interval configured -> always run
    ])
    def test_interval_check_combinations(
        self, temp_status_file,
        interval_min, backup_min_ago, check_min_ago, check_has_changes, expected_should_backup
    ):
        """Test various combinations of interval, backup time, and check time."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            status = {"backup": {}, "change_checks": {}}

            if backup_min_ago is not None:
                backup_time = (now - timedelta(minutes=backup_min_ago)).isoformat()
                status["backup"]["test-repo"] = {"last_backup": backup_time}

            if check_min_ago is not None:
                check_time = (now - timedelta(minutes=check_min_ago)).isoformat()
                status["change_checks"]["test-repo:/source"] = {
                    "last_check": check_time,
                    "has_changes": check_has_changes
                }

            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            should_run, _ = utils.should_backup("test-repo", interval_seconds=interval_min*60)
            assert should_run is expected_should_backup, (
                f"interval={interval_min}m, backup={backup_min_ago}m ago, "
                f"check={check_min_ago}m ago, has_changes={check_has_changes} "
                f"-> expected {expected_should_backup}, got {should_run}"
            )


class TestHealthCheckUsesPerRepoStatus:
    """Tests that health check uses per-repo status (not per-source)."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_health_check_reads_repo_key(self, temp_status_file):
        """Health check should read backup[repo_name], not backup[repo:source]."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            five_min_ago = (now - timedelta(minutes=5)).isoformat()

            status = {
                "backup": {
                    "my-repo": {  # Per-repo key
                        "last_backup": five_min_ago,
                        "last_backup_success": True,
                        "snapshot_id": "abc123"
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            is_healthy, msg, info = utils.get_repository_health("my-repo", stale_minutes=60)

            assert is_healthy is True
            assert "5m" in msg or "5 m" in msg.lower() or info.get("snapshot_id") == "abc123"
