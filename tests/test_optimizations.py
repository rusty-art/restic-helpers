"""
Tests for restic helpers optimization features:
- Enhanced status file with richer backup metadata
- Fast interval checks using status file
- Skip-if-unchanged detection (USN Journal + dry-run fallback)
- Fast health checks using cached status

Following TDD - these tests are written before the implementation.
"""
import pytest
import os
import sys
import json
import tempfile
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock

# Add parent directory to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import restic_utils as utils


class TestEnhancedStatusFile:
    """Tests for enhanced status file structure."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        """Create a temporary status file location."""
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_update_backup_status_success_updates_last_backup(self, temp_status_file):
        """Test that successful backup updates last_backup timestamp."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # Note: update_backup_status now uses per-repo keys (no source parameter)
            utils.update_backup_status(
                repo_name="test-repo",
                success=True,
                snapshot_id="abc123"
            )

            status = utils._load_status_file()
            entry = status["backup"]["test-repo"]  # Per-repo key

            assert "last_backup" in entry
            assert entry["last_backup_success"] is True
            assert entry["last_backup_error"] is None
            assert entry["snapshot_id"] == "abc123"

    def test_update_backup_status_failure_preserves_last_backup(self, temp_status_file):
        """Test that failed backup does NOT overwrite last_backup."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # First, create a successful backup
            utils.update_backup_status(
                repo_name="test-repo",
                success=True,
                snapshot_id="abc123"
            )

            status = utils._load_status_file()
            original_last_backup = status["backup"]["test-repo"]["last_backup"]

            # Now simulate a failed backup
            utils.update_backup_status(
                repo_name="test-repo",
                success=False,
                error="repository locked"
            )

            status = utils._load_status_file()
            entry = status["backup"]["test-repo"]

            # last_backup should NOT have changed
            assert entry["last_backup"] == original_last_backup
            # But attempt info should be updated
            assert entry["last_backup_success"] is False
            assert entry["last_backup_error"] == "repository locked"
            assert "last_backup_attempt" in entry

    def test_update_backup_status_stores_stats(self, temp_status_file):
        """Test that backup stats are stored correctly."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            utils.update_backup_status(
                repo_name="test-repo",
                success=True,
                snapshot_id="abc123",
                files_new=5,
                files_changed=10,
                files_unmodified=1000,
                data_added=1048576,
                total_bytes_processed=52428800
            )

            status = utils._load_status_file()
            entry = status["backup"]["test-repo"]

            assert entry["files_new"] == 5
            assert entry["files_changed"] == 10
            assert entry["files_unmodified"] == 1000
            assert entry["data_added"] == 1048576
            assert entry["total_bytes_processed"] == 52428800

    def test_update_last_check_time(self, temp_status_file):
        """Test updating last_check timestamp."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            utils.update_last_check(
                repo_name="test-repo",
                source="/path/to/source",
                has_changes=False
            )

            status = utils._load_status_file()
            entry = status["backup"]["test-repo:/path/to/source"]

            assert "last_check" in entry
            assert entry["last_check_has_changes"] is False

    def test_update_last_check_and_backup_status_use_different_keys(self, temp_status_file):
        """Test that backup status uses per-repo keys and last_check uses per-source keys."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # Backup status uses per-repo key (no source)
            utils.update_backup_status(
                repo_name="test-repo",
                success=True,
                snapshot_id="abc123"
            )

            # Last check uses per-source key (repo:source)
            utils.update_last_check(
                repo_name="test-repo",
                source="/path/to/source",
                has_changes=True
            )

            status = utils._load_status_file()

            # Backup info is under per-repo key
            backup_entry = status["backup"]["test-repo"]
            assert backup_entry["snapshot_id"] == "abc123"
            assert "last_backup" in backup_entry

            # Check info is under per-source key
            check_entry = status["backup"]["test-repo:/path/to/source"]
            assert "last_check" in check_entry
            assert check_entry["last_check_has_changes"] is True


class TestFastIntervalChecks:
    """Tests for fast interval checks using status file."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        """Create a temporary status file location."""
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_get_last_backup_time_from_status(self, temp_status_file):
        """Test getting last backup time from status file (per-repo key)."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            # Create a backup entry with per-repo key
            now = datetime.now(timezone.utc)
            status = {
                "backup": {
                    "test-repo": {  # Per-repo key (not per-source)
                        "last_backup": now.isoformat(),
                        "last_backup_success": True
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            result = utils.get_last_backup_time_from_status("test-repo")

            assert result is not None
            # Should be within 1 second of now
            assert abs((result - now).total_seconds()) < 1

    def test_get_last_backup_time_from_status_missing(self, temp_status_file):
        """Test getting last backup time when no status exists."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            result = utils.get_last_backup_time_from_status("nonexistent-repo")
            assert result is None

    def test_get_last_check_info(self, temp_status_file):
        """Test getting last check info from status file."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            status = {
                "backup": {
                    "test-repo:/path/to/source": {
                        "last_backup": (now - timedelta(hours=1)).isoformat(),
                        "last_check": now.isoformat(),
                        "last_check_has_changes": True
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            last_check, has_changes = utils.get_last_check_info("test-repo", "/path/to/source")

            assert last_check is not None
            assert has_changes is True


class TestSkipIfUnchangedConfig:
    """Tests for skip-if-unchanged YAML configuration."""

    def test_skip_if_unchanged_is_valid_field(self):
        """Test that skip-if-unchanged is a valid repo field."""
        assert 'skip-if-unchanged' in utils.VALID_REPO_FIELDS


class TestUSNJournalDetection:
    """Tests for USN Journal change detection on Windows."""

    def test_is_ntfs_volume_c_drive(self):
        """Test NTFS detection for C: drive (typically NTFS on Windows)."""
        if sys.platform != "win32":
            pytest.skip("Windows-only test")

        # C: drive should be NTFS on most Windows systems
        result = utils.is_ntfs_volume("C:/Users/test")
        assert isinstance(result, bool)

    def test_is_ntfs_volume_invalid_path(self):
        """Test NTFS detection handles invalid paths gracefully."""
        if sys.platform != "win32":
            pytest.skip("Windows-only test")

        # Should return False for invalid/non-existent drive
        result = utils.is_ntfs_volume("Z:/nonexistent")
        assert result is False

    def test_is_ntfs_volume_linux_path(self):
        """Test NTFS detection returns False for Linux-style paths."""
        if sys.platform != "win32":
            pytest.skip("Windows-only test")

        # Linux paths should return False
        result = utils.is_ntfs_volume("/home/user/data")
        assert result is False

    def test_usn_journal_available_returns_tuple(self):
        """Test usn_journal_available returns (bool, optional_error)."""
        if sys.platform != "win32":
            pytest.skip("Windows-only test")

        available, error = utils.usn_journal_available("C:")
        assert isinstance(available, bool)
        if not available:
            assert isinstance(error, str)
        else:
            assert error is None

    @patch('platform.system')
    @patch('subprocess.run')
    def test_usn_journal_available_success(self, mock_run, mock_system):
        """Test USN journal detection when fsutil succeeds."""
        mock_system.return_value = 'Windows'
        # Must include "Usn Journal ID" - that's what the function checks for
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="Usn Journal ID      : 0x01db4a5c6789\nFirst Usn: 0x0\nNext Usn: 0x12345678",
            stderr=""
        )

        available, error = utils.usn_journal_available("C:")

        assert available is True
        assert error is None

    @patch('platform.system')
    @patch('subprocess.run')
    def test_usn_journal_available_not_enabled(self, mock_run, mock_system):
        """Test USN journal detection when journal is not enabled."""
        mock_system.return_value = 'Windows'
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="Error")

        available, error = utils.usn_journal_available("C:")

        assert available is False
        assert "not enabled" in error.lower() or "C:" in error


class TestChangeDetection:
    """Tests for the change detection mechanism."""

    def test_should_use_usn_for_ntfs_non_wsl(self):
        """Test that USN Journal is preferred for NTFS non-WSL sources."""
        if sys.platform != "win32":
            pytest.skip("Windows-only test")

        repo_config = {
            'name': 'test-repo',
            'wsl': False,
            'skip-if-unchanged': True
        }
        source = "C:/Users/test/data"

        method = utils.get_change_detection_method(repo_config, source)

        # Always uses dry-run (USN disabled - no path filtering support)
        assert method == 'dry-run'

    def test_should_use_dryrun_for_wsl(self):
        """Test that dry-run is used for WSL sources (ext4)."""
        repo_config = {
            'name': 'test-repo',
            'wsl': True,
            'skip-if-unchanged': True
        }
        source = "/home/alice/projects"

        method = utils.get_change_detection_method(repo_config, source)

        # WSL sources must use dry-run (no USN Journal on ext4)
        assert method == 'dry-run'


class TestParseBackupJsonOutput:
    """Tests for parsing restic backup --json output."""

    def test_parse_backup_summary(self):
        """Test parsing backup JSON summary."""
        json_output = '''{"message_type":"status","percent_done":0.5}
{"message_type":"status","percent_done":1.0}
{"message_type":"summary","files_new":5,"files_changed":10,"files_unmodified":1000,"data_added":1048576,"total_bytes_processed":52428800,"snapshot_id":"abc12345"}'''

        stats = utils.parse_backup_json_output(json_output)

        assert stats['files_new'] == 5
        assert stats['files_changed'] == 10
        assert stats['files_unmodified'] == 1000
        assert stats['data_added'] == 1048576
        assert stats['total_bytes_processed'] == 52428800
        assert stats['snapshot_id'] == "abc12345"

    def test_parse_backup_no_summary(self):
        """Test parsing output without summary returns empty dict."""
        json_output = '''{"message_type":"status","percent_done":0.5}
{"message_type":"status","percent_done":1.0}'''

        stats = utils.parse_backup_json_output(json_output)

        assert stats == {}

    def test_parse_backup_empty_output(self):
        """Test parsing empty output returns empty dict."""
        stats = utils.parse_backup_json_output("")
        assert stats == {}

    def test_parse_backup_invalid_json(self):
        """Test parsing invalid JSON is handled gracefully."""
        json_output = "not valid json\nalso not json"

        stats = utils.parse_backup_json_output(json_output)

        assert stats == {}

    def test_parse_backup_has_changes_detection(self):
        """Test detecting changes from parsed output."""
        # No changes
        stats_no_changes = {'files_new': 0, 'files_changed': 0, 'files_unmodified': 1000}
        assert utils.backup_has_changes(stats_no_changes) is False

        # New files
        stats_new = {'files_new': 5, 'files_changed': 0, 'files_unmodified': 1000}
        assert utils.backup_has_changes(stats_new) is True

        # Changed files
        stats_changed = {'files_new': 0, 'files_changed': 10, 'files_unmodified': 1000}
        assert utils.backup_has_changes(stats_changed) is True

        # Both
        stats_both = {'files_new': 5, 'files_changed': 10, 'files_unmodified': 1000}
        assert utils.backup_has_changes(stats_both) is True


class TestFastHealthChecks:
    """Tests for fast health checks using cached status."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        """Create a temporary status file location."""
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_get_repository_health_from_status_healthy(self, temp_status_file):
        """Test health check from status file for healthy repo (per-repo key)."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            status = {
                "backup": {
                    "test-repo": {  # Per-repo key
                        "last_backup": now.isoformat(),
                        "last_backup_success": True,
                        "snapshot_id": "abc123"
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            is_healthy, message, info = utils.get_repository_health_from_status(
                "test-repo",
                stale_minutes=60
            )

            assert is_healthy is True
            assert "OK" in message or "0m" in message
            assert info is not None

    def test_get_repository_health_from_status_stale(self, temp_status_file):
        """Test health check from status file for stale repo (per-repo key)."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            old_time = datetime.now(timezone.utc) - timedelta(hours=2)
            status = {
                "backup": {
                    "test-repo": {  # Per-repo key
                        "last_backup": old_time.isoformat(),
                        "last_backup_success": True
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            is_healthy, message, info = utils.get_repository_health_from_status(
                "test-repo",
                stale_minutes=60  # 1 hour threshold
            )

            assert is_healthy is False
            assert "STALE" in message.upper() or "2h" in message

    def test_get_repository_health_from_status_missing(self, temp_status_file):
        """Test health check when no status data exists."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            is_healthy, message, info = utils.get_repository_health_from_status(
                "nonexistent-repo",
                stale_minutes=60
            )

            assert is_healthy is False
            assert info is None
            assert "no status" in message.lower() or "thorough" in message.lower()

    def test_get_repository_health_from_status_recent_failure(self, temp_status_file):
        """Test health check shows warning for recent backup failure (per-repo key)."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            good_backup = datetime.now(timezone.utc) - timedelta(minutes=30)
            failed_attempt = datetime.now(timezone.utc) - timedelta(minutes=5)
            status = {
                "backup": {
                    "test-repo": {  # Per-repo key
                        "last_backup": good_backup.isoformat(),
                        "last_backup_attempt": failed_attempt.isoformat(),
                        "last_backup_success": False,
                        "last_backup_error": "repository locked"
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            is_healthy, message, info = utils.get_repository_health_from_status(
                "test-repo",
                stale_minutes=60
            )

            # Should still be healthy (last good backup within threshold)
            # but info should indicate recent failure
            assert is_healthy is True  # based on last_backup
            assert info["last_backup_success"] is False


class TestSkipIfUnchangedLogic:
    """Tests for the skip-if-unchanged decision logic."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        """Create a temporary status file location."""
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_should_skip_when_no_changes_and_has_changes_false(self, temp_status_file):
        """Test skipping when we already know there are no changes."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            status = {
                "backup": {
                    "test-repo:/path": {
                        "last_backup": now.isoformat(),
                        "last_check": now.isoformat(),
                        "last_check_has_changes": False
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            # If last_check_has_changes is False and we just checked,
            # we need to re-check (time has passed)
            # This function should return the stored has_changes value
            _, has_changes = utils.get_last_check_info("test-repo", "/path")
            assert has_changes is False

    def test_should_backup_when_has_changes_true(self, temp_status_file):
        """Test that we backup when has_changes is True (skip re-check)."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            status = {
                "backup": {
                    "test-repo:/path": {
                        "last_backup": (now - timedelta(hours=1)).isoformat(),
                        "last_check": now.isoformat(),
                        "last_check_has_changes": True
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            # When has_changes is True, we should skip re-checking and go straight to backup
            _, has_changes = utils.get_last_check_info("test-repo", "/path")
            assert has_changes is True


class TestShouldBackupFastIntervalLogic:
    """Tests for interval check considering last_check when has_changes=False."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        """Create a temporary status file location."""
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_interval_uses_last_check_when_no_changes(self, temp_status_file):
        """Bug fix: when skip-if-unchanged skips (no changes), interval should
        use max(last_backup, last_check) to avoid re-running dry-run.

        Uses should_backup_per_repo which reads:
        - backup[repo_name] for last_backup (per-repo)
        - change_checks[repo:source] for last_check (per-source)
        """
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            # Scenario: backup ran 30 min ago, check ran 5 min ago (found no changes)
            # With 15min interval, should NOT backup (last_check was 5 min ago)
            status = {
                "backup": {
                    "test-repo": {  # Per-repo key
                        "last_backup": (now - timedelta(minutes=30)).isoformat(),
                    }
                },
                "change_checks": {
                    "test-repo:/path": {  # Per-source key
                        "last_check": (now - timedelta(minutes=5)).isoformat(),
                        "has_changes": False
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            should_backup, elapsed = utils.should_backup_per_repo(
                "test-repo", interval_seconds=15*60
            )
            # Should NOT backup - only 5 minutes since last_check (which found no changes)
            assert should_backup is False
            assert elapsed is not None
            assert elapsed < 10 * 60  # less than 10 minutes

    def test_interval_ignores_last_check_when_has_changes(self, temp_status_file):
        """When has_changes=True, interval should only use last_backup (changes pending).

        Uses should_backup_per_repo which reads:
        - backup[repo_name] for last_backup (per-repo)
        - change_checks[repo:source] for last_check (per-source)
        """
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            now = datetime.now(timezone.utc)
            # Scenario: backup ran 30 min ago, check ran 5 min ago (found changes!)
            # With 15min interval, SHOULD backup (30 min since last actual backup)
            status = {
                "backup": {
                    "test-repo": {  # Per-repo key
                        "last_backup": (now - timedelta(minutes=30)).isoformat(),
                    }
                },
                "change_checks": {
                    "test-repo:/path": {  # Per-source key
                        "last_check": (now - timedelta(minutes=5)).isoformat(),
                        "has_changes": True  # Changes pending!
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            should_backup, elapsed = utils.should_backup_per_repo(
                "test-repo", interval_seconds=15*60
            )
            # SHOULD backup - 30 minutes since last actual backup (changes pending)
            assert should_backup is True
            assert elapsed is not None
            assert elapsed >= 30 * 60 - 5  # ~30 minutes (allow small variance)
