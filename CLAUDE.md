# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Python scripts for automating multi-repository Restic backups. Driven by a single YAML config (`restic-helpers.yaml`). Primarily targets Windows (with VSS, Task Scheduler, toast notifications) but designed for cross-platform use.

## Running Tests

```bash
pytest                           # Run all tests
pytest tests/test_utils.py       # Run a single test file
pytest tests/test_utils.py -k "test_name"  # Run a specific test
```

Tests mock `subprocess.run` via an autouse fixture in `tests/conftest.py` that blocks Task Scheduler (`schtasks`) and PowerShell toast commands, while allowing real `restic`, `rclone`, `where`/`which` commands through. Some integration tests (`test_restic_integration.py`, `test_integration.py`) require restic installed locally.

## Architecture

**Shared library:** `restic_utils.py` (~2700 lines) contains all shared logic:
- Config loading/validation from YAML
- `ResticRunner` class — wraps restic CLI execution, handles password resolution (10-step lookup chain), VSS, WSL path conversion
- `RcloneSyncRunner` class — handles pre-backup sync-from and post-backup sync-to via rclone
- Windows Task Scheduler registration
- Status file management (`~/.restic-helpers-status.json`) for tracking last backup/prune/sync times
- USN Journal change detection (Windows NTFS fast path for skip-if-unchanged)
- Toast notifications (Windows PowerShell)

**Scripts** (each is a standalone CLI entry point, imports `restic_utils`):
- `restic-start-backups.py` — main backup orchestrator (init repos, backup, forget, prune, sync)
- `restic-health-check.py` — staleness monitoring with fast mode (reads status file) and thorough mode (queries restic)
- `restic-find-files.py` — file search across snapshots with interactive restore
- `restic-stop-backups.py` — unregister scheduled tasks

**Config:** `restic-helpers.yaml` (git-ignored, contains passwords). `restic-helpers.template.yaml` is the committed template.

## Key Design Patterns

- All scripts use `argparse` and support `--dry-run`, `--log-level`, `--repo` filtering
- Multi-source backups: all sources in one repo go into a single `restic backup` command (one snapshot)
- Skip-if-unchanged: USN Journal on NTFS for fast change detection, falls back to restic dry-run
- Interval tracking: backup-interval and prune-interval use timestamps in the status JSON file
- Password resolution follows a 10-step priority chain (see docstring at top of `restic_utils.py`)
- Config field names use kebab-case in YAML (`backup-interval`, `sync-to`, `keep-daily`)
