"""Source-path validation must not warn about Linux paths on `wsl: true` repos.

Those paths live inside WSL and cannot be checked from Windows; the warning
"Source path does not exist" was pure noise for every dotfile added to the
WSL-side jobs (2026-09-03).
"""
import os
import sys
import textwrap

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import restic_utils as utils


class TestValidateSourcePathsWsl:

    def test_wsl_paths_are_not_validated(self):
        all_valid, warnings = utils.validate_source_paths(
            ['/home/alice/.ssh', '/etc/wsl.conf', '/mnt/c/Users/nobody/.wslconfig'],
            'linux-src-backup', wsl=True)
        assert all_valid is True
        assert warnings == []

    def test_non_wsl_paths_still_warn(self):
        all_valid, warnings = utils.validate_source_paths(
            ['/nonexistent/path/12345'], 'test-repo', wsl=False)
        assert all_valid is False
        assert len(warnings) == 1 and 'does not exist' in warnings[0]


class TestLoadConfigWslRepo:

    def test_load_config_skips_source_validation_for_wsl_repo(self, tmp_path, capsys):
        cfg = tmp_path / "restic-helpers.yaml"
        cfg.write_text(textwrap.dedent("""
            repositories:
              - name: wsl-repo
                repo: D:/backups/restic/x
                password: pw
                wsl: true
                sources:
                  - /home/alice/projects
                  - /home/alice/.ssh
              - name: win-repo
                repo: D:/backups/restic/y
                password: pw
                sources:
                  - /definitely/not/here/98765
        """), encoding='utf-8')
        utils.load_config(str(cfg), validate_sources=True)
        err = capsys.readouterr().err
        assert 'wsl-repo' not in err
        assert "does not exist for 'win-repo'" in err
