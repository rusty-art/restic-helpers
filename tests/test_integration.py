"""
Integration tests for restic-helpers scripts.

These tests require restic to be installed and available in PATH.
They test the main scripts' helper functions and integration with the utility module.

NOTE: These tests do NOT perform actual backup operations - they test
helper functions, command building, and workflow logic.
"""
import pytest
import os
import sys
import subprocess
import importlib.util

# Import restic_utils
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils

# Import scripts
def import_script(name):
    file_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name)
    spec = importlib.util.spec_from_file_location("module.name", file_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Check if restic is available
def restic_available():
    """Check if restic is available in PATH."""
    try:
        result = subprocess.run(
            ['restic', 'version'],
            capture_output=True,
            text=True,
            timeout=5
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


restic_start = import_script("restic-start-backups.py")
restic_find = import_script("restic-find-files.py")
restic_health = import_script("restic-health-check.py")


class TestBackupCommandBuilding:
    """Test backup command construction."""

    def test_build_backup_command_basic(self):
        """Test basic backup command building."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents']
        }
        source = repo_config['sources'][0]

        cmd = restic_start.build_backup_command(repo_config, source)

        assert cmd[0] == 'backup'
        assert source in cmd

    def test_build_backup_command_with_excludes(self):
        """Test backup command with exclude patterns."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents'],
            'exclude': ['*.tmp', 'node_modules/', '__pycache__/']
        }
        source = repo_config['sources'][0]

        cmd = restic_start.build_backup_command(repo_config, source)

        assert '--exclude' in cmd
        assert '*.tmp' in cmd
        assert 'node_modules/' in cmd
        assert '__pycache__/' in cmd

    def test_build_backup_command_with_tags(self):
        """Test backup command with tags."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents'],
            'tags': ['important', 'daily']
        }
        source = repo_config['sources'][0]

        cmd = restic_start.build_backup_command(repo_config, source)

        assert '--tag' in cmd
        assert 'important' in cmd
        assert 'daily' in cmd

    def test_build_backup_command_with_vss(self):
        """Test backup command with VSS enabled (Windows only)."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents'],
            'use-vss': True
        }
        source = repo_config['sources'][0]

        cmd = restic_start.build_backup_command(repo_config, source)

        # VSS flag is only added on Windows
        if sys.platform == 'win32':
            assert '--use-fs-snapshot' in cmd
        else:
            # On non-Windows, VSS flag should not be added
            assert '--use-fs-snapshot' not in cmd


class TestForgetCommandBuilding:
    """Test forget/retention command construction."""

    def test_build_forget_command_no_retention(self):
        """Test that no command is built when no retention policy."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents']
        }

        cmd = restic_start.build_forget_command(repo_config)
        assert cmd is None

    def test_build_forget_command_with_retention(self):
        """Test forget command with retention policy."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents'],
            'retention': {
                'keep-last': 10,
                'keep-daily': 7,
                'keep-weekly': 4
            }
        }

        cmd = restic_start.build_forget_command(repo_config)

        assert cmd is not None
        assert cmd[0] == 'forget'
        assert '--keep-last' in cmd
        assert '10' in cmd
        assert '--keep-daily' in cmd
        assert '7' in cmd
        assert '--keep-weekly' in cmd
        assert '4' in cmd

    def test_build_forget_command_with_prune(self):
        """Test forget command with prune flag."""
        repo_config = {
            'name': 'test',
            'repo': 'C:/backup/repo',
            'sources': ['C:/Users/test/Documents'],
            'retention': {'keep-last': 5}
        }

        cmd = restic_start.build_forget_command(repo_config, prune=True)

        assert cmd is not None
        assert '--prune' in cmd


class TestResticRunnerIntegration:
    """Test ResticRunner with actual restic calls (safe operations only)."""

    @pytest.mark.skipif(not restic_available(), reason="restic not available")
    def test_runner_version_check(self):
        """Test that we can check restic version via runner."""
        runner = utils.ResticRunner(skip_config=True)

        success, stdout, stderr, _ = runner.run(['version'])

        assert success
        assert 'restic' in stdout.lower()

    @pytest.mark.skipif(not restic_available(), reason="restic not available")
    def test_runner_help_command(self):
        """Test running restic help command."""
        runner = utils.ResticRunner(skip_config=True)

        success, stdout, stderr, _ = runner.run(['--help'])

        assert success
        # Help output should mention common commands
        assert 'backup' in stdout.lower() or 'backup' in stderr.lower()


class TestPreflightChecks:
    """Test preflight validation logic."""

    def test_preflight_detects_missing_tools(self):
        """Test preflight checks detect missing tools."""
        # This tests the logic, not actual tool presence
        config = {
            'repositories': [{
                'name': 'test',
                'repo': 'C:/test/repo',
                'sources': ['C:/test/source'],
                'password': 'test'
            }]
        }
        runner = utils.ResticRunner(skip_config=True)

        # Preflight should work if restic is available
        if restic_available():
            ok, errors = restic_start.preflight_checks(config, runner)
            # Should pass basic checks (password is configured)
            assert ok or any('password' not in e.lower() for e in errors)


class TestHealthCheckFunctions:
    """Test health check helper functions."""

    def test_format_age_various_durations(self):
        """Test age formatting across various durations."""
        # Minutes
        assert restic_health.format_age(1) == "1m"
        assert restic_health.format_age(59) == "59m"

        # Hours
        assert restic_health.format_age(60) == "1h 0m"
        assert restic_health.format_age(61) == "1h 1m"
        assert restic_health.format_age(1439) == "23h 59m"

        # Days
        assert restic_health.format_age(1440) == "1d 0h"
        assert restic_health.format_age(1441) == "1d 0h"
        assert restic_health.format_age(2880) == "2d 0h"


class TestFindFilesFunctions:
    """Test find files helper functions."""

    def test_parse_snapshot_time(self):
        """Test parsing snapshot time strings to timestamps."""
        # Zulu time
        ts1 = restic_find.parse_snapshot_time("2025-01-15T10:30:00Z")
        assert ts1 > 0

        # With timezone
        ts2 = restic_find.parse_snapshot_time("2025-01-15T10:30:00+11:00")
        assert ts2 > 0

        # Empty string
        ts3 = restic_find.parse_snapshot_time("")
        assert ts3 == 0

        # Invalid string
        ts4 = restic_find.parse_snapshot_time("invalid")
        assert ts4 == 0

    def test_format_time(self):
        """Test formatting time strings for display."""
        # Zulu time
        formatted = restic_find.format_time("2025-01-15T10:30:00Z")
        assert "2025-01-15" in formatted

        # Empty
        formatted_empty = restic_find.format_time("")
        assert formatted_empty == "unknown"


class TestSyncValidation:
    """Test sync path validation safety checks."""

    def test_validate_prevents_empty_paths(self, tmp_path):
        """Test that empty paths are rejected."""
        runner = utils.RcloneSyncRunner()

        # Empty source
        is_valid, error = runner.validate_sync_paths(
            "",
            {'type': 'rclone', 'remote-path': 'onedrive:test'}
        )
        assert is_valid is False

    def test_validate_prevents_root_sync(self, tmp_path):
        """Test that syncing to root of remote is prevented."""
        runner = utils.RcloneSyncRunner()

        # Root path
        is_valid, error = runner.validate_sync_paths(
            str(tmp_path),
            {'type': 'rclone', 'remote-path': 'onedrive:/'}
        )
        assert is_valid is False
        assert 'root' in error.lower()

        # Empty path after colon
        is_valid, error = runner.validate_sync_paths(
            str(tmp_path),
            {'type': 'rclone', 'remote-path': 'onedrive:'}
        )
        assert is_valid is False

    def test_validate_requires_remote_path(self, tmp_path):
        """Test that remote-path is required."""
        runner = utils.RcloneSyncRunner()

        is_valid, error = runner.validate_sync_paths(
            str(tmp_path),
            {'type': 'rclone'}
        )
        assert is_valid is False
        assert 'required' in error.lower()
