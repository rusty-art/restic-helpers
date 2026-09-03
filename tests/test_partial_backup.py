"""Tests for partial-backup (restic exit code 3) handling.

Restic exits 3 when the snapshot was created but some files could not be
read.  That snapshot is INCOMPLETE and must be recorded as a failure so the
health check surfaces it and the next cycle retries.  Seen for real on
2026-09-03: a VSS shadow vanished mid-run, 140 files were unreadable, and the
helper still reported "[OK]".
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils


ERROR_LINE = ('{"message_type":"error","error":{"message":"C:\\\\pics\\\\a.jpg: CreateFile '
              '\\\\\\\\?\\\\GLOBALROOT\\\\Device\\\\HarddiskVolumeShadowCopy288\\\\pics\\\\a.jpg: '
              'A device which does not exist was specified."},"during":"archival",'
              '"item":"C:\\\\pics\\\\a.jpg"}')
ERROR_LINE_2 = ('{"message_type":"error","error":{"message":"failed to save C:\\\\pics\\\\b.mov: '
                'read: A device which does not exist was specified."},"during":"archival",'
                '"item":"C:\\\\pics\\\\b.mov"}')
STATUS_LINE = '{"message_type":"status","percent_done":0.5,"total_files":10}'
SUMMARY_LINE = ('{"message_type":"summary","files_new":5,"files_changed":0,"files_unmodified":0,'
                '"data_added":100,"total_bytes_processed":100,"snapshot_id":"abc123def456"}')


class TestParseBackupErrors:
    """utils.parse_backup_errors() counts restic error events in --json output."""

    def test_counts_error_events_and_reports_first_item(self):
        output = "\n".join([STATUS_LINE, ERROR_LINE, STATUS_LINE, ERROR_LINE_2, SUMMARY_LINE])
        result = utils.parse_backup_errors(output)
        assert result["count"] == 2
        assert result["first_item"] == "C:\\pics\\a.jpg"

    def test_no_errors(self):
        output = "\n".join([STATUS_LINE, SUMMARY_LINE])
        assert utils.parse_backup_errors(output) == {"count": 0, "first_item": None}

    def test_empty_and_garbage_input(self):
        assert utils.parse_backup_errors("") == {"count": 0, "first_item": None}
        assert utils.parse_backup_errors("not json\n{broken") == {"count": 0, "first_item": None}

    def test_error_without_item_still_counted(self):
        line = '{"message_type":"error","error":{"message":"failed to delete VSS snapshot"},"during":"archival"}'
        result = utils.parse_backup_errors(line)
        assert result["count"] == 1
        assert result["first_item"] is None


class TestPartialBackupStatus:
    """A partial backup must be recorded so the health check sees it."""

    @pytest.fixture
    def temp_status_file(self, tmp_path):
        status_file = tmp_path / ".restic-helpers-status.json"
        with patch.object(utils, 'STATUS_FILE', str(status_file)):
            yield status_file

    def test_partial_backup_is_a_backup_error_and_does_not_advance_last_backup(self, temp_status_file):
        with patch.object(utils, 'STATUS_FILE', str(temp_status_file)):
            utils.update_backup_status("pics", success=True, snapshot_id="good1111",
                                       timestamp="2026-09-02T00:00:00+00:00")
            utils.update_backup_status("pics", success=False,
                                       error="Partial backup (restic exit 3): 140 file(s) unreadable",
                                       timestamp="2026-09-03T00:00:00+00:00")

            entry = utils._load_status_file()["backup"]["pics"]
            assert entry["last_backup_success"] is False
            assert entry["last_backup"] == "2026-09-02T00:00:00+00:00"   # not advanced
            assert entry["snapshot_id"] == "good1111"                    # last GOOD snapshot kept

            errors = utils.get_all_backup_errors()
            assert [e["repo"] for e in errors] == ["pics"]
            assert "Partial backup" in errors[0]["error"]
