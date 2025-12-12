"""
Tests for restic_utils.py - Core utilities for Restic backup scripts.
"""
import pytest
import os
import sys
import tempfile

# Add parent directory to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import restic_utils as utils


class TestUtils:
    """Tests for utility functions."""

    def test_format_timestamp_utc(self):
        """Test UTC timestamp formatting."""
        ts = "2025-11-22T05:04:01Z"
        formatted = utils.format_timestamp_utc(ts)
        assert formatted == "2025-11-22 05:04:01Z"

    def test_format_timestamp_local(self):
        """Test local timestamp formatting."""
        ts = "2025-11-22T05:04:01Z"
        formatted = utils.format_timestamp_local(ts)
        # Should contain date and timezone offset
        assert "2025-11-22" in formatted
        assert "+" in formatted or "-" in formatted

    def test_parse_interval_minutes(self):
        """Test parsing minute intervals."""
        assert utils.parse_interval("60m") == 3600
        assert utils.parse_interval("30m") == 1800
        assert utils.parse_interval("1m") == 60

    def test_parse_interval_hours(self):
        """Test parsing hour intervals."""
        assert utils.parse_interval("1h") == 3600
        assert utils.parse_interval("24h") == 86400

    def test_parse_interval_seconds(self):
        """Test parsing second intervals."""
        assert utils.parse_interval("60s") == 60
        assert utils.parse_interval("3600s") == 3600

    def test_parse_interval_default(self):
        """Test default interval for empty string."""
        assert utils.parse_interval("") == 3600  # 1 hour default
        assert utils.parse_interval(None) == 3600

    def test_format_size(self):
        """Test size formatting."""
        assert utils.format_size(100) == "100 B"
        assert "KB" in utils.format_size(1024)
        assert "MB" in utils.format_size(1024 * 1024)
        assert "GB" in utils.format_size(1024 * 1024 * 1024)

    def test_is_rclone_repo(self):
        """Test rclone repo detection."""
        assert utils.is_rclone_repo("rclone:onedrive:/backup") is True
        assert utils.is_rclone_repo("rclone:gdrive:/backup") is True
        assert utils.is_rclone_repo("C:/restic-repos/mybackup") is False
        assert utils.is_rclone_repo("/home/user/backups") is False

    def test_is_cloud_path(self):
        """Test cloud path detection."""
        assert utils.is_cloud_path("onedrive:backup/folder") is True
        assert utils.is_cloud_path("gdrive:my-backups") is True
        assert utils.is_cloud_path("C:/local/path") is False  # Windows drive
        assert utils.is_cloud_path("/unix/path") is False

    def test_has_sync_destinations(self):
        """Test sync destination detection."""
        repo_with_sync = {
            'name': 'test',
            'sync-to': [{'type': 'rclone', 'remote-path': 'onedrive:test'}]
        }
        repo_without_sync = {'name': 'test'}
        repo_empty_sync = {'name': 'test', 'sync-to': []}

        assert utils.has_sync_destinations(repo_with_sync) is True
        assert utils.has_sync_destinations(repo_without_sync) is False
        assert utils.has_sync_destinations(repo_empty_sync) is False


class TestResticRunner:
    """Tests for ResticRunner class."""

    def test_init_skip_config(self):
        """Test initialization without config file."""
        runner = utils.ResticRunner(skip_config=True)
        assert runner.config == {}

    def test_get_password_explicit(self):
        """Test explicit password from config."""
        runner = utils.ResticRunner(skip_config=True)
        config = {'name': 'test', 'password': 'explicit-pass'}
        password, method = runner.get_password(config)
        assert password == 'explicit-pass'
        assert method == 'password'

    def test_get_password_env_var(self):
        """Test password from environment variable."""
        runner = utils.ResticRunner(skip_config=True)

        # Set up test env var
        os.environ['RESTIC_PASSWORD_TEST_REPO'] = 'env-pass'
        try:
            config = {'name': 'test-repo'}
            password, method = runner.get_password(config)
            assert password == 'env-pass'
            assert method == 'env'
        finally:
            del os.environ['RESTIC_PASSWORD_TEST_REPO']

    def test_get_password_password_env_field(self):
        """Test password from password_env config field."""
        runner = utils.ResticRunner(skip_config=True)

        os.environ['MY_CUSTOM_PASSWORD'] = 'custom-pass'
        try:
            config = {'name': 'test', 'password_env': 'MY_CUSTOM_PASSWORD'}
            password, method = runner.get_password(config)
            assert password == 'custom-pass'
            assert method == 'password_env'
        finally:
            del os.environ['MY_CUSTOM_PASSWORD']

    def test_get_password_file_method(self):
        """Test password_file fallback."""
        runner = utils.ResticRunner(skip_config=True)
        config = {'name': 'test', 'password_file': '/path/to/password'}
        password, method = runner.get_password(config)
        assert password is None
        assert method == 'password_file'

    def test_get_password_none(self):
        """Test no password configured."""
        runner = utils.ResticRunner(skip_config=True)
        config = {'name': 'test'}
        password, method = runner.get_password(config)
        assert password is None
        assert method == 'none'

    def test_normalize_repo_name(self):
        """Test repo name normalization for env vars."""
        runner = utils.ResticRunner(skip_config=True)
        assert runner._normalize_repo_name('my-backup') == 'MY_BACKUP'
        assert runner._normalize_repo_name('test repo') == 'TEST_REPO'
        assert runner._normalize_repo_name('MyRepo') == 'MYREPO'


class TestRcloneSyncRunner:
    """Tests for RcloneSyncRunner class."""

    def test_get_destination_id_rclone(self):
        """Test destination ID generation for rclone."""
        config = {'type': 'rclone', 'remote-path': 'onedrive:backups/myrepo'}
        dest_id = utils.RcloneSyncRunner.get_destination_id(config)
        assert dest_id == 'rclone:onedrive:backups/myrepo'

    def test_get_destination_id_unknown(self):
        """Test destination ID for unknown type."""
        config = {'type': 'other'}
        dest_id = utils.RcloneSyncRunner.get_destination_id(config)
        assert dest_id == 'other:unknown'

    def test_validate_sync_paths_missing_source(self, tmp_path):
        """Test validation fails for non-existent source."""
        runner = utils.RcloneSyncRunner()
        dest_config = {'type': 'rclone', 'remote-path': 'onedrive:test'}

        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path / "nonexistent"),
            dest_config=dest_config
        )
        assert is_valid is False
        assert "does not exist" in error

    def test_validate_sync_paths_missing_remote_path(self, tmp_path):
        """Test validation fails for missing remote-path."""
        runner = utils.RcloneSyncRunner()
        dest_config = {'type': 'rclone'}

        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path),
            dest_config=dest_config
        )
        assert is_valid is False
        assert "required" in error.lower()

    def test_validate_sync_paths_root_remote(self, tmp_path):
        """Test validation fails for root remote path."""
        runner = utils.RcloneSyncRunner()
        dest_config = {'type': 'rclone', 'remote-path': 'onedrive:/'}

        # Create a file in tmp_path so it's not empty
        (tmp_path / "test.txt").write_text("test")

        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path),
            dest_config=dest_config
        )
        assert is_valid is False
        assert "root" in error.lower()

    def test_validate_sync_paths_valid(self, tmp_path):
        """Test validation passes for valid paths."""
        runner = utils.RcloneSyncRunner()
        dest_config = {'type': 'rclone', 'remote-path': 'onedrive:backups/test'}

        # Create a file in tmp_path so it's not empty
        (tmp_path / "test.txt").write_text("test")

        is_valid, error = runner.validate_sync_paths(
            source_path=str(tmp_path),
            dest_config=dest_config
        )
        assert is_valid is True
        assert error == ""


class TestConfigLoading:
    """Tests for config loading functions."""

    def test_validate_source_paths_existing(self, tmp_path):
        """Test source path validation for existing paths."""
        all_valid, warnings = utils.validate_source_paths(
            [str(tmp_path)],
            'test-repo'
        )
        assert all_valid is True
        assert len(warnings) == 0

    def test_validate_source_paths_missing(self):
        """Test source path validation for missing paths."""
        all_valid, warnings = utils.validate_source_paths(
            ['/nonexistent/path/12345'],
            'test-repo'
        )
        assert all_valid is False
        assert len(warnings) == 1
        assert 'does not exist' in warnings[0]


class TestToolChecks:
    """Tests for tool availability checks."""

    def test_check_tool_available_restic(self):
        """Test restic availability check (should pass if restic installed)."""
        is_available, result = utils.check_tool_available('restic')
        # This test documents behavior - restic may or may not be installed
        assert isinstance(is_available, bool)
        assert isinstance(result, str)

    def test_check_tool_available_nonexistent(self):
        """Test tool check for non-existent tool."""
        is_available, result = utils.check_tool_available('nonexistent_tool_12345')
        assert is_available is False
        assert 'not found' in result.lower()

    def test_get_restic_install_instructions(self):
        """Test install instructions generation."""
        instructions = utils.get_restic_install_instructions()
        assert 'restic' in instructions.lower()
        assert 'install' in instructions.lower()

    def test_get_rclone_install_instructions(self):
        """Test rclone install instructions generation."""
        instructions = utils.get_rclone_install_instructions()
        assert 'rclone' in instructions.lower()
        assert 'install' in instructions.lower()
