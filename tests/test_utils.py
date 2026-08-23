"""
Tests for restic_utils.py - Core utilities for Restic backup scripts.

This file contains additional utility tests that complement test_restic_utils.py.
"""
import pytest
import os
import sys
import importlib.util
from datetime import datetime, timezone, timedelta

# Import restic_utils
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils

# Dynamically import scripts to test their parsing logic
def import_script(name):
    file_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name)
    spec = importlib.util.spec_from_file_location("module.name", file_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

restic_health = import_script("restic-health-check.py")
restic_find = import_script("restic-find-files.py")


class TestUtils:
    def test_format_timestamp_utc(self):
        ts = "2025-11-22T05:04:01Z"
        formatted = utils.format_timestamp_utc(ts)
        assert formatted == "2025-11-22 05:04:01Z"

    def test_format_timestamp_local(self):
        ts = "2025-11-22T05:04:01Z"
        formatted = utils.format_timestamp_local(ts)
        # Should have date and timezone offset
        assert "2025-11-22" in formatted
        # Local time formatting varies by system timezone

    def test_get_password(self):
        runner = utils.ResticRunner(skip_config=True)

        # Test explicit config
        config = {'name': 'test', 'password': 'explicit-pass'}
        password, method = runner.get_password(config)
        assert password == 'explicit-pass'
        assert method == 'password'

        # Test ENV var
        os.environ['RESTIC_PASSWORD_TEST_REPO'] = 'env-pass'
        config_env = {'name': 'test-repo'}
        password, method = runner.get_password(config_env)
        assert password == 'env-pass'
        assert method == 'env'
        del os.environ['RESTIC_PASSWORD_TEST_REPO']


class TestHealthCheckHelpers:
    def test_format_age_minutes(self):
        """Test age formatting for minutes."""
        assert restic_health.format_age(30) == "30m"
        assert restic_health.format_age(59) == "59m"

    def test_format_age_hours(self):
        """Test age formatting for hours."""
        assert restic_health.format_age(60) == "1h 0m"
        assert restic_health.format_age(90) == "1h 30m"
        assert restic_health.format_age(120) == "2h 0m"

    def test_format_age_days(self):
        """Test age formatting for days."""
        assert restic_health.format_age(1440) == "1d 0h"
        assert restic_health.format_age(1500) == "1d 1h"
        assert restic_health.format_age(2880) == "2d 0h"

    def test_get_snapshot_age_minutes(self):
        """Test snapshot age calculation."""
        # Create a snapshot dict with a recent timestamp
        now = datetime.now(timezone.utc)
        # Create timestamp 30 minutes ago using timedelta (safer than replace)
        past = now - timedelta(minutes=30)
        timestamp = past.strftime("%Y-%m-%dT%H:%M:%SZ")

        snapshot = {'time': timestamp}
        age = restic_health.get_snapshot_age_minutes(snapshot)

        # Age should be close to 30 minutes (allow some variance for test execution)
        assert age is not None
        assert 28 <= age <= 32


class TestSyncFromErrorFiltering:
    """check_sync_from_errors must only report combos still present in config."""

    @pytest.fixture
    def status_with_sync_errors(self, tmp_path):
        """Status file with two failed sync-from entries for different repos."""
        import json
        from unittest.mock import patch
        status_file = tmp_path / ".restic-helpers-status.json"
        status_file.write_text(json.dumps({
            "sync_from": {
                "repo-a://wsl.localhost/Ubuntu/home/alice/projects:C:/copy": {
                    "last_sync": "2026-08-11T05:36:03+00:00",
                    "success": False,
                    "error": "rclone sync failed with exit code 3"
                },
                "repo-b:remote:src:C:/dest": {
                    "last_sync": "2026-08-12T00:00:00+00:00",
                    "success": False,
                    "error": "rclone sync failed with exit code 1"
                }
            }
        }))
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_configured_sync_error_reported(self, status_with_sync_errors):
        """An error whose repo/source/destination is still configured is reported."""
        config = {'repositories': [
            {'name': 'repo-a', 'sync-from': [
                {'type': 'rclone',
                 'source': '//wsl.localhost/Ubuntu/home/alice/projects',
                 'destination': 'C:/copy'}
            ]},
        ]}
        errors = restic_health.check_sync_from_errors(config)
        assert len(errors) == 1
        assert errors[0]['repo'] == 'repo-a'

    def test_unconfigured_sync_error_ignored(self, status_with_sync_errors):
        """Stale errors for repos with no sync-from configured are dropped."""
        config = {'repositories': [
            {'name': 'repo-a'},  # sync-from removed/disabled
            {'name': 'repo-b'},
        ]}
        assert restic_health.check_sync_from_errors(config) == []

    def test_changed_source_destination_ignored(self, status_with_sync_errors):
        """A stale error whose source/destination no longer matches config is dropped."""
        config = {'repositories': [
            {'name': 'repo-a', 'sync-from': [
                {'type': 'rclone', 'source': '//new/source', 'destination': 'C:/copy'}
            ]},
        ]}
        assert restic_health.check_sync_from_errors(config) == []

    def test_repo_filter_applies(self, status_with_sync_errors):
        """repo_filter still narrows the configured results."""
        config = {'repositories': [
            {'name': 'repo-a', 'sync-from': [
                {'type': 'rclone',
                 'source': '//wsl.localhost/Ubuntu/home/alice/projects',
                 'destination': 'C:/copy'}
            ]},
            {'name': 'repo-b', 'sync-from': [
                {'type': 'rclone', 'source': 'remote:src', 'destination': 'C:/dest'}
            ]},
        ]}
        errors = restic_health.check_sync_from_errors(config, repo_filter=['repo-b'])
        assert len(errors) == 1
        assert errors[0]['repo'] == 'repo-b'


class TestFindFilesHelpers:
    def test_parse_snapshot_time_zulu(self):
        """Test snapshot time parsing for Zulu time."""
        ts = restic_find.parse_snapshot_time("2025-01-15T10:30:00Z")
        assert ts > 0

    def test_parse_snapshot_time_with_tz(self):
        """Test snapshot time parsing with timezone offset."""
        ts = restic_find.parse_snapshot_time("2025-01-15T10:30:00+11:00")
        assert ts > 0

    def test_parse_snapshot_time_empty(self):
        """Test snapshot time parsing with empty string."""
        ts = restic_find.parse_snapshot_time("")
        assert ts == 0

    def test_format_time(self):
        """Test time formatting for display."""
        formatted = restic_find.format_time("2025-01-15T10:30:00Z")
        assert "2025-01-15" in formatted
        assert ":" in formatted


class TestRcloneSyncRunner:
    """Tests for RcloneSyncRunner sync path validation."""

    def test_validate_sync_paths_empty_source(self, tmp_path):
        """Test validation fails for empty source path."""
        runner = utils.RcloneSyncRunner()
        dest_config = {'type': 'rclone', 'remote-path': 'onedrive:test'}

        is_valid, error = runner.validate_sync_paths(
            source_path="",
            dest_config=dest_config
        )
        assert is_valid is False
        # Error message says "does not exist or is not a directory" for empty path
        assert "does not exist" in error.lower() or "not a directory" in error.lower()

    def test_validate_sync_paths_invalid_rclone_format(self, tmp_path):
        """Test validation fails for invalid rclone path format."""
        runner = utils.RcloneSyncRunner()
        dest_config = {'type': 'rclone', 'remote-path': 'no-colon-here'}

        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path),
            dest_config=dest_config
        )
        assert is_valid is False
        assert "format" in error.lower()

    def test_validate_sync_paths_prevent_root_sync(self, tmp_path):
        """Test validation prevents syncing to root of remote."""
        runner = utils.RcloneSyncRunner()

        # Test syncing to root with empty path after colon
        dest_config = {'type': 'rclone', 'remote-path': 'onedrive:'}
        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path),
            dest_config=dest_config
        )
        assert is_valid is False
        assert "root" in error.lower()

    def test_validate_sync_paths_valid_config(self, tmp_path):
        """Test validation passes for valid configuration."""
        runner = utils.RcloneSyncRunner()

        # Create a file so the directory isn't empty
        (tmp_path / "test.txt").write_text("test content")

        dest_config = {'type': 'rclone', 'remote-path': 'onedrive:backups/my-repo'}
        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path),
            dest_config=dest_config
        )
        assert is_valid is True
        assert error == ""


class TestConfigValidation:
    """Tests for config loading and validation."""

    def test_valid_repo_fields(self):
        """Test that all documented fields are in VALID_REPO_FIELDS."""
        # These are the documented fields from restic_utils.py docstring
        documented_fields = {
            'name', 'repo', 'password', 'password_env', 'password_file', 'password_command',
            'sources', 'exclude', 'exclude_file', 'exclude_if_present',
            'retention', 'use-vss', 'sync-from', 'sync-to', 'tags', 'one-file-system',
            'backup-interval', 'prune-interval', 'wsl',
            'skip-if-unchanged',  # Added for optimization feature
        }
        assert documented_fields == utils.VALID_REPO_FIELDS

    def test_required_repo_fields(self):
        """Test that required fields are defined."""
        required = {'name', 'repo', 'sources'}
        assert required == utils.REQUIRED_REPO_FIELDS


class TestCloudPathDetection:
    """Tests for cloud/rclone path detection."""

    def test_is_rclone_repo_true(self):
        """Test rclone repo detection for valid rclone paths."""
        assert utils.is_rclone_repo("rclone:onedrive:/backup") is True
        assert utils.is_rclone_repo("rclone:gdrive:/backup") is True
        assert utils.is_rclone_repo("rclone:s3:/bucket") is True

    def test_is_rclone_repo_false(self):
        """Test rclone repo detection for non-rclone paths."""
        assert utils.is_rclone_repo("C:/restic-repos/mybackup") is False
        assert utils.is_rclone_repo("/home/user/backups") is False
        assert utils.is_rclone_repo("onedrive:backup") is False  # Missing rclone: prefix

    def test_is_cloud_path_true(self):
        """Test cloud path detection for valid cloud paths."""
        assert utils.is_cloud_path("onedrive:backup/folder") is True
        assert utils.is_cloud_path("gdrive:my-backups") is True
        assert utils.is_cloud_path("s3:bucket-name/path") is True

    def test_is_cloud_path_false(self):
        """Test cloud path detection for local paths."""
        assert utils.is_cloud_path("C:/local/path") is False  # Windows drive
        assert utils.is_cloud_path("D:/backup") is False
        assert utils.is_cloud_path("/unix/path") is False
        assert utils.is_cloud_path("") is False
        assert utils.is_cloud_path("no-colon-path") is False
