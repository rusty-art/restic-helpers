"""Tests for USN Journal change detection.

These tests verify:
1. USN detection method selection (NTFS vs non-NTFS, WSL, etc.)
2. USN availability checking
3. USN change detection with proper fallbacks
4. USN state tracking in status file

NOTE: USN is currently disabled (always falls back to dry-run).
These tests are skipped by default. Run with --run-usn flag:
    pytest tests/test_usn.py --run-usn -v
Or set environment variable:
    RUN_USN_TESTS=1 pytest tests/test_usn.py -v
"""

import pytest
import json
import os
import sys

# Skip all tests in this module unless explicitly requested
_run_usn = os.environ.get('RUN_USN_TESTS', '').lower() in ('1', 'true', 'yes')
pytestmark = pytest.mark.skipif(
    not _run_usn,
    reason="USN disabled - run with: RUN_USN_TESTS=1 pytest tests/test_usn.py"
)
import platform
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock
import subprocess

# Import module under test
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils


class TestUsnMethodSelection:
    """Tests for get_change_detection_method()."""

    def test_wsl_repo_uses_dry_run(self):
        """WSL repos should always use dry-run (ext4 filesystem)."""
        repo_config = {'name': 'linux-backup', 'wsl': True}
        method = utils.get_change_detection_method(repo_config, '/home/user/projects')
        assert method == 'dry-run'

    @patch('platform.system')
    def test_non_windows_uses_dry_run(self, mock_system):
        """Non-Windows platforms should use dry-run."""
        mock_system.return_value = 'Linux'
        repo_config = {'name': 'backup'}
        method = utils.get_change_detection_method(repo_config, '/path/to/source')
        assert method == 'dry-run'

    @patch('platform.system')
    @patch.object(utils, 'is_ntfs_volume')
    def test_non_ntfs_uses_dry_run(self, mock_ntfs, mock_system):
        """Non-NTFS volumes (FAT32, exFAT) should use dry-run."""
        mock_system.return_value = 'Windows'
        mock_ntfs.return_value = False
        repo_config = {'name': 'backup'}
        method = utils.get_change_detection_method(repo_config, 'D:/usb-drive/backup')
        assert method == 'dry-run'

    @patch('platform.system')
    @patch.object(utils, 'is_ntfs_volume')
    @patch.object(utils, 'usn_journal_available')
    def test_ntfs_with_usn_still_uses_dry_run(self, mock_usn, mock_ntfs, mock_system):
        """NTFS volumes with USN available still use dry-run.

        USN is disabled because it detects whole-drive changes, not path-specific.
        See get_change_detection_method() docstring for details.
        """
        mock_system.return_value = 'Windows'
        mock_ntfs.return_value = True
        mock_usn.return_value = (True, None)
        repo_config = {'name': 'backup'}
        method = utils.get_change_detection_method(repo_config, 'C:/Users/alice/mysrc')
        assert method == 'dry-run'  # Always dry-run - USN lacks path filtering

    @patch('platform.system')
    @patch.object(utils, 'is_ntfs_volume')
    @patch.object(utils, 'usn_journal_available')
    def test_ntfs_without_usn_uses_dry_run(self, mock_usn, mock_ntfs, mock_system):
        """NTFS volumes without USN access should fallback to dry-run."""
        mock_system.return_value = 'Windows'
        mock_ntfs.return_value = True
        mock_usn.return_value = (False, "Access denied (requires admin)")
        repo_config = {'name': 'backup'}
        method = utils.get_change_detection_method(repo_config, 'C:/Users/alice/mysrc')
        assert method == 'dry-run'


class TestIsNtfsVolume:
    """Tests for is_ntfs_volume()."""

    @patch('platform.system')
    def test_non_windows_returns_false(self, mock_system):
        """Non-Windows platforms should return False."""
        mock_system.return_value = 'Linux'
        assert utils.is_ntfs_volume('/home/user/data') is False

    @pytest.mark.skipif(platform.system() != 'Windows', reason="Windows-only test")
    def test_c_drive_is_ntfs(self):
        """C: drive on Windows is typically NTFS."""
        # This is a real test that runs on Windows
        result = utils.is_ntfs_volume('C:/Users')
        # Most Windows systems have NTFS on C:
        assert isinstance(result, bool)

    @patch('platform.system')
    def test_handles_invalid_path(self, mock_system):
        """Should handle invalid/empty paths gracefully."""
        mock_system.return_value = 'Windows'
        # Should not raise, should return False
        result = utils.is_ntfs_volume('')
        assert result is False


class TestUsnJournalAvailable:
    """Tests for usn_journal_available()."""

    @patch('platform.system')
    def test_non_windows_returns_false(self, mock_system):
        """Non-Windows should return (False, message)."""
        mock_system.return_value = 'Linux'
        available, error = utils.usn_journal_available('/path')
        assert available is False
        assert 'Windows' in error

    @patch('platform.system')
    @patch('subprocess.run')
    def test_fsutil_success(self, mock_run, mock_system):
        """Should return True when fsutil succeeds."""
        mock_system.return_value = 'Windows'
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='Usn Journal ID      : 0x01db4a5c6789\nFirst Usn: 0x0\nNext Usn: 0x12345678',
            stderr=''
        )
        available, error = utils.usn_journal_available('C:/test')
        assert available is True
        assert error is None

    @patch('platform.system')
    @patch('subprocess.run')
    def test_access_denied(self, mock_run, mock_system):
        """Should detect access denied error (not admin)."""
        mock_system.return_value = 'Windows'
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout='',
            stderr='Error: Access is denied.'
        )
        available, error = utils.usn_journal_available('C:/test')
        assert available is False
        assert 'admin' in error.lower() or 'denied' in error.lower()

    @patch('platform.system')
    @patch('subprocess.run')
    def test_journal_not_enabled(self, mock_run, mock_system):
        """Should detect when USN journal is not enabled."""
        mock_system.return_value = 'Windows'
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout='',
            stderr='Error: The specified file is not found.'
        )
        available, error = utils.usn_journal_available('D:/external')
        assert available is False
        assert 'not enabled' in error.lower() or 'error' in error.lower()

    @patch('platform.system')
    @patch('subprocess.run')
    def test_timeout_handled(self, mock_run, mock_system):
        """Should handle subprocess timeout."""
        mock_system.return_value = 'Windows'
        mock_run.side_effect = subprocess.TimeoutExpired('fsutil', 5)
        available, error = utils.usn_journal_available('C:/test')
        assert available is False
        assert 'timeout' in error.lower()


class TestCheckUsnChanges:
    """Tests for check_usn_changes()."""

    @patch('platform.system')
    def test_non_windows_assumes_changes(self, mock_system):
        """Non-Windows should return (True, [], None) - assume changes."""
        mock_system.return_value = 'Linux'
        has_changes, files, usn = utils.check_usn_changes('/path', since_usn=100)
        assert has_changes is True
        assert files == []
        assert usn is None

    @patch('platform.system')
    @patch('subprocess.run')
    def test_first_run_assumes_changes(self, mock_run, mock_system):
        """First run (no since_usn) should assume changes exist."""
        mock_system.return_value = 'Windows'
        # Mock queryjournal to return current USN
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='Usn Journal ID: 0x123\nNext Usn: 0x456789',
            stderr=''
        )
        has_changes, files, usn = utils.check_usn_changes('C:/test', since_usn=None)
        assert has_changes is True
        # Should still return current USN for next time
        assert usn is not None or usn == 0x456789

    @patch('platform.system')
    @patch('subprocess.run')
    def test_no_changes_detected(self, mock_run, mock_system):
        """Should return False when no relevant changes in USN records."""
        mock_system.return_value = 'Windows'

        def side_effect(cmd, **kwargs):
            if 'queryjournal' in cmd:
                return MagicMock(
                    returncode=0,
                    stdout='Usn Journal ID: 0x123\nNext Usn: 0x1000',
                    stderr=''
                )
            elif 'readjournal' in cmd:
                # No records returned (nothing changed)
                return MagicMock(
                    returncode=0,
                    stdout='',
                    stderr=''
                )
            return MagicMock(returncode=1)

        mock_run.side_effect = side_effect
        has_changes, files, usn = utils.check_usn_changes('C:/test', since_usn=0x500)
        assert has_changes is False
        assert files == []

    @patch('platform.system')
    @patch('subprocess.run')
    def test_changes_detected(self, mock_run, mock_system):
        """Should return True when file changes are in USN records."""
        mock_system.return_value = 'Windows'

        def side_effect(cmd, **kwargs):
            if 'queryjournal' in cmd:
                return MagicMock(
                    returncode=0,
                    stdout='Usn Journal ID: 0x123\nNext Usn: 0x2000',
                    stderr=''
                )
            elif 'readjournal' in cmd:
                # Record with FILE_CREATE reason - actual fsutil format
                return MagicMock(
                    returncode=0,
                    stdout='''Usn               : 26644002784
File name         : newfile.txt
File name length  : 22
Reason            : 0x00000100: File create
Time stamp        : 13/12/2025 17:42:39
File attributes   : 0x00000020: Archive
''',
                    stderr=''
                )
            return MagicMock(returncode=1)

        mock_run.side_effect = side_effect
        has_changes, files, usn = utils.check_usn_changes('C:/test', since_usn=0x1000)
        assert has_changes is True
        assert files == []  # No longer tracking file names (faster)

    @patch('platform.system')
    @patch('subprocess.run')
    def test_readjournal_timeout(self, mock_run, mock_system):
        """Should handle timeout during readjournal (assume changes)."""
        mock_system.return_value = 'Windows'

        def side_effect(cmd, **kwargs):
            if 'queryjournal' in cmd:
                return MagicMock(returncode=0, stdout='Next Usn: 0x1000', stderr='')
            elif 'readjournal' in cmd:
                raise subprocess.TimeoutExpired('fsutil', 30)
            return MagicMock(returncode=1)

        mock_run.side_effect = side_effect
        has_changes, files, usn = utils.check_usn_changes('C:/test', since_usn=0x500)
        assert has_changes is True  # Assume changes on error


class TestUsnStatusTracking:
    """Tests for USN state in status file."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_update_source_check_with_usn(self, temp_status_file):
        """Should save USN info when detection_method='usn'."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            utils.update_source_check(
                repo_name="my-repo",
                source="C:/Users/alice/mysrc",
                has_changes=False,
                detection_method='usn',
                last_usn=12345678,
                usn_journal_id=0x01db4a5c
            )

            status = utils._load_status_file()
            key = "my-repo:C:/Users/alice/mysrc"
            entry = status['change_checks'][key]

            assert entry['has_changes'] is False
            assert entry['detection_method'] == 'usn'
            assert entry['last_usn'] == 12345678
            assert entry['usn_journal_id'] == 0x01db4a5c

    def test_get_last_usn_info(self, temp_status_file):
        """Should retrieve saved USN info."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            status = {
                "change_checks": {
                    "my-repo:C:/test": {
                        "last_check": "2024-01-15T10:00:00Z",
                        "has_changes": False,
                        "detection_method": "usn",
                        "last_usn": 999888777,
                        "usn_journal_id": 123456
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            last_usn, journal_id = utils.get_last_usn_info("my-repo", "C:/test")
            assert last_usn == 999888777
            assert journal_id == 123456

    def test_get_last_usn_info_missing(self, temp_status_file):
        """Should return (None, None) when no USN info exists."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            with open(temp_status_file, 'w') as f:
                json.dump({}, f)

            last_usn, journal_id = utils.get_last_usn_info("my-repo", "C:/test")
            assert last_usn is None
            assert journal_id is None

    def test_clear_change_flags_preserves_usn(self, temp_status_file):
        """clear_change_flags should preserve USN tracking info."""
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            status = {
                "change_checks": {
                    "my-repo:/source1": {
                        "last_check": "2024-01-01T10:00:00Z",
                        "has_changes": True,
                        "detection_method": "usn",
                        "last_usn": 12345,
                        "usn_journal_id": 99999
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

            utils.clear_change_flags("my-repo", ["/source1"])

            status = utils._load_status_file()
            entry = status["change_checks"]["my-repo:/source1"]

            # has_changes should be cleared
            assert entry["has_changes"] is False
            # USN info should be preserved for next check
            assert entry.get("last_usn") == 12345
            assert entry.get("usn_journal_id") == 99999


class TestUsnJournalReset:
    """Tests for handling USN journal resets/rollovers."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    @patch('platform.system')
    @patch('subprocess.run')
    def test_detects_journal_id_change(self, mock_run, mock_system, temp_status_file):
        """Should detect when journal ID changes (journal was reset)."""
        mock_system.return_value = 'Windows'

        # Old status has different journal ID
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            status = {
                "change_checks": {
                    "my-repo:C:/test": {
                        "detection_method": "usn",
                        "last_usn": 12345,
                        "usn_journal_id": 111111  # OLD journal ID
                    }
                }
            }
            with open(temp_status_file, 'w') as f:
                json.dump(status, f)

        # Current journal has different ID
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='Usn Journal ID      : 0x222222\nNext Usn: 0x1000',  # NEW journal ID
            stderr=''
        )

        current_journal_id = utils.get_usn_journal_id('C:')
        _, saved_journal_id = utils.get_last_usn_info("my-repo", "C:/test")

        # Journal IDs should not match - indicates reset
        assert current_journal_id != saved_journal_id


class TestUsnReasonCodes:
    """Tests for USN reason code filtering."""

    def test_file_create_is_change(self):
        """FILE_CREATE should be detected as a change."""
        assert (utils.USN_REASON_FILE_CREATE & utils.USN_CHANGE_REASONS) != 0

    def test_file_delete_is_change(self):
        """FILE_DELETE should be detected as a change."""
        assert (utils.USN_REASON_FILE_DELETE & utils.USN_CHANGE_REASONS) != 0

    def test_data_overwrite_is_change(self):
        """DATA_OVERWRITE should be detected as a change."""
        assert (utils.USN_REASON_DATA_OVERWRITE & utils.USN_CHANGE_REASONS) != 0

    def test_rename_is_change(self):
        """RENAME_NEW_NAME should be detected as a change."""
        assert (utils.USN_REASON_RENAME_NEW_NAME & utils.USN_CHANGE_REASONS) != 0

    def test_security_change_not_in_mask(self):
        """SECURITY_CHANGE should NOT trigger backup (just ACL changes)."""
        # This is intentional - ACL changes alone shouldn't trigger backup
        assert (utils.USN_REASON_SECURITY_CHANGE & utils.USN_CHANGE_REASONS) == 0

    def test_basic_info_change_not_in_mask(self):
        """BASIC_INFO_CHANGE should NOT trigger backup (just timestamps)."""
        # Timestamp-only changes shouldn't trigger backup
        assert (utils.USN_REASON_BASIC_INFO_CHANGE & utils.USN_CHANGE_REASONS) == 0
