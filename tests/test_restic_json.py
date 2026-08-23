"""Tests for restic >= 0.18/0.19 JSON output handling.

Covers:
- exit_error lines that restic 0.19 emits on stderr when --json is set
- check --json summary parsing (restic 0.18+)
- backup_start / backup_end / total_duration in backup summaries (0.19+)
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import restic_utils as utils


@pytest.fixture
def temp_status_file(tmp_path):
    status_file = tmp_path / ".restic-helpers-status.json"
    with patch.object(utils, 'STATUS_FILE', str(status_file)):
        yield status_file


class TestNormalizeResticStderr:
    """restic 0.19 formats fatal errors as JSON on stderr when --json is used."""

    def test_exit_error_line_is_replaced_with_message(self):
        stderr = '{"message_type":"exit_error","code":12,"message":"Fatal: wrong password or no key found"}'
        assert utils.normalize_restic_stderr(stderr) == "Fatal: wrong password or no key found"

    def test_plain_text_lines_are_preserved(self):
        stderr = "C:/missing does not exist, skipping\n"
        assert utils.normalize_restic_stderr(stderr) == "C:/missing does not exist, skipping"

    def test_mixed_text_and_json(self):
        stderr = (
            "C:/missing does not exist, skipping\n"
            '{"message_type":"exit_error","code":1,"message":"Fatal: all source directories/files do not exist"}\n'
        )
        assert utils.normalize_restic_stderr(stderr) == (
            "C:/missing does not exist, skipping\n"
            "Fatal: all source directories/files do not exist"
        )

    def test_unrelated_json_lines_are_left_alone(self):
        stderr = '{"message_type":"status","percent_done":0.5}'
        assert utils.normalize_restic_stderr(stderr) == stderr

    def test_empty_and_none(self):
        assert utils.normalize_restic_stderr("") == ""
        assert utils.normalize_restic_stderr(None) == ""


class TestParseCheckJsonOutput:
    """restic check --json emits a single summary line (0.18+)."""

    def test_clean_repository(self):
        stdout = '{"message_type":"summary","num_errors":0,"broken_packs":null,"suggest_repair_index":false,"suggest_prune":false}'
        result = utils.parse_check_json_output(stdout)
        assert result == {
            'num_errors': 0,
            'broken_packs': [],
            'suggest_repair_index': False,
            'suggest_prune': False,
        }

    def test_errors_with_suggestions(self):
        stdout = (
            '{"message_type":"status","percent_done":1.0}\n'
            '{"message_type":"summary","num_errors":3,"broken_packs":["abc","def"],'
            '"suggest_repair_index":true,"suggest_prune":true}'
        )
        result = utils.parse_check_json_output(stdout)
        assert result['num_errors'] == 3
        assert result['broken_packs'] == ["abc", "def"]
        assert result['suggest_repair_index'] is True
        assert result['suggest_prune'] is True

    def test_no_summary_returns_none(self):
        assert utils.parse_check_json_output("") is None
        assert utils.parse_check_json_output("plain text output") is None
        assert utils.parse_check_json_output('{"message_type":"status"}') is None


class TestFormatCheckResult:
    def test_passed(self):
        ok, msg = utils.format_check_result({'num_errors': 0, 'broken_packs': [],
                                             'suggest_repair_index': False, 'suggest_prune': False})
        assert ok is True
        assert msg == "Repository check passed"

    def test_failed_with_suggestions(self):
        ok, msg = utils.format_check_result({'num_errors': 2, 'broken_packs': ['a'],
                                             'suggest_repair_index': True, 'suggest_prune': True})
        assert ok is False
        assert "2 error(s)" in msg
        assert "1 broken pack(s)" in msg
        assert "restic repair index" in msg
        assert "restic prune" in msg


def _repo_entry(repo_name):
    """Per-repo backup entry as written to the status file."""
    return utils._load_status_file()['backup'][repo_name]


class TestBackupSummaryTiming:
    """restic 0.19 adds backup_start/backup_end; total_duration exists since 0.17."""

    SUMMARY = (
        '{"message_type":"summary","files_new":1,"files_changed":0,"files_unmodified":0,'
        '"data_added":8282,"total_bytes_processed":6,"total_duration":0.727927,'
        '"backup_start":"2026-08-23T13:50:53.9099434+10:00",'
        '"backup_end":"2026-08-23T13:50:54.6378773+10:00","snapshot_id":"a085242b"}'
    )

    def test_timing_fields_parsed(self):
        stats = utils.parse_backup_json_output(self.SUMMARY)
        assert stats['total_duration'] == 0.727927
        assert stats['backup_start'] == "2026-08-23T13:50:53.9099434+10:00"
        assert stats['backup_end'] == "2026-08-23T13:50:54.6378773+10:00"

    def test_timing_fields_absent_on_old_restic(self):
        old = '{"message_type":"summary","files_new":1,"files_changed":0,"snapshot_id":"abc"}'
        stats = utils.parse_backup_json_output(old)
        assert stats['total_duration'] is None
        assert stats['backup_start'] is None
        assert stats['backup_end'] is None

    def test_duration_stored_in_status(self, temp_status_file):
        utils.update_backup_status("repo-x", success=True, snapshot_id="abc",
                                   duration_seconds=12.5)
        assert _repo_entry("repo-x")['duration_seconds'] == 12.5

    def test_duration_preserved_on_skip_and_failure(self, temp_status_file):
        utils.update_backup_status("repo-x", success=True, snapshot_id="abc",
                                   duration_seconds=12.5)
        utils.update_backup_status("repo-x", success=True, skipped=True)
        assert _repo_entry("repo-x")['duration_seconds'] == 12.5
        utils.update_backup_status("repo-x", success=False, error="boom")
        assert _repo_entry("repo-x")['duration_seconds'] == 12.5
