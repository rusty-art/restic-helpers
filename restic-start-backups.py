#!/usr/bin/env python
"""
restic-start-backups.py - Create Restic backups with auto-scheduling.

Creates backups (snapshots) for all configured repositories and sources. Features:
- Automatic repository initialization if needed
- Retention policy enforcement (forget/prune)
- Windows Task Scheduler auto-registration (runs every 15 minutes)
- VSS support for locked files on Windows
- Admin elevation required for VSS support

Usage:
    python restic-start-backups.py              # Run backups (auto-registers on first admin run)
    python restic-start-backups.py --dry-run    # Show what would be done
    python restic-start-backups.py --prune      # Force prune now (skips backup if interval not elapsed)
    python restic-start-backups.py --no-elevation  # Skip admin elevation (no VSS support)
    python restic-start-backups.py --register   # Register scheduled task only (no backup)

On first admin run, auto-registers 'ResticHelperBackup' task to run every 15 minutes.

Requires:
    - restic-helpers.yaml with repository definitions
    - Password configured via yaml, environment variable, or .env file
    - restic CLI installed and in PATH
    - Admin rights for VSS and Task Scheduler (Windows)
"""
import os
import sys
import logging
import argparse
import subprocess
import signal
import atexit
import json
import time
from datetime import datetime, timezone
from typing import Dict, Any, List, Tuple, Optional

import restic_utils as utils

# Logging configured in main() after argument parsing

# Track child processes for cleanup on Ctrl-C
_child_processes: List[subprocess.Popen] = []

# Default (can be overridden in restic-helpers.yaml under 'settings')
DEFAULT_BACKUP_INTERVAL_MINUTES = 15
TASK_NAME = "ResticHelperBackup"


def cleanup_child_processes():
    """Kill any child processes that may still be running."""
    for proc in _child_processes:
        try:
            if proc.poll() is None:  # Still running
                logging.debug(f"Terminating child process {proc.pid}")
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception as e:
            logging.debug(f"Error terminating process: {e}")
    _child_processes.clear()


def signal_handler(signum, frame):
    """Handle Ctrl-C by cleaning up child processes."""
    print("\n[INTERRUPTED] Cleaning up...")
    cleanup_child_processes()
    sys.exit(130)  # Standard exit code for Ctrl-C


def preflight_checks(config: Dict[str, Any], runner: utils.ResticRunner) -> Tuple[bool, List[str]]:
    """Perform pre-flight validation before starting backups.

    Checks:
    1. Restic is installed and available
    2. Rclone is installed if any repo needs cloud sync
    3. All repository passwords are available
    4. Source paths exist (warnings only)

    Args:
        config: Loaded configuration dict
        runner: ResticRunner instance (for password lookup)

    Returns:
        Tuple of (all_checks_passed, list_of_error_messages)
    """
    errors = []
    warnings = []

    # Check if any repo has sync-to using rclone or is an rclone backend
    needs_rclone = False
    for repo in config.get('repositories', []):
        # Check if repo itself uses rclone backend
        if utils.is_rclone_repo(repo.get('repo', '')):
            needs_rclone = True
            break
        # Check sync-to destinations
        for dest in repo.get('sync-to', []):
            if dest.get('type') == 'rclone':
                needs_rclone = True
                break
        # Check sync-from sources
        for src in repo.get('sync-from', []):
            if src.get('type', 'rclone') == 'rclone':
                needs_rclone = True
                break
        if needs_rclone:
            break

    # 1. Validate required tools
    tools_ok, tool_errors = utils.validate_required_tools(require_rclone=needs_rclone)
    if not tools_ok:
        errors.extend(tool_errors)

    # 2. Validate passwords for all repositories
    for repo in config.get('repositories', []):
        repo_name = repo.get('name', 'unknown')
        password, method = runner.get_password(repo)
        if not password and method == "none":
            # Check if password_file or password_command is specified
            if not repo.get('password_file') and not repo.get('password_command'):
                errors.append(f"ERROR: No password configured for repository '{repo_name}'")

    # 3. Check source paths exist (warnings, not errors)
    # Skip check for WSL repos - Linux paths can't be validated from Windows
    for repo in config.get('repositories', []):
        repo_name = repo.get('name', 'unknown')
        use_wsl = repo.get('wsl', False)
        for source in repo.get('sources', []):
            if not use_wsl and not os.path.exists(source):
                warnings.append(f"Warning: Source path does not exist for '{repo_name}': {source}")

    # 4. If rclone is needed, validate remotes are configured
    if needs_rclone and tools_ok:
        sync_runner = utils.RcloneSyncRunner()
        for repo in config.get('repositories', []):
            repo_name = repo.get('name', 'unknown')
            # Check rclone repo backend
            repo_path = repo.get('repo', '')
            if utils.is_rclone_repo(repo_path):
                # Extract remote name from rclone:remote:path
                parts = repo_path.split(':')
                if len(parts) >= 2:
                    remote_name = parts[1]
                    if not sync_runner.check_rclone_remote_configured(remote_name):
                        errors.append(f"ERROR: rclone remote '{remote_name}' not configured for '{repo_name}'")
                        errors.append(f"  Run 'rclone config' to set up the '{remote_name}' remote.")

            # Check sync-to destinations
            for dest in repo.get('sync-to', []):
                if dest.get('type') == 'rclone':
                    remote_path = dest.get('remote-path', '')
                    if ':' in remote_path:
                        remote_name = remote_path.split(':')[0]
                        if not sync_runner.check_rclone_remote_configured(remote_name):
                            errors.append(f"ERROR: rclone remote '{remote_name}' not configured for '{repo_name}'")
                            errors.append(f"  Run 'rclone config' to set up the '{remote_name}' remote.")

    # Print warnings (but don't fail)
    for warning in warnings:
        print(warning, file=sys.stderr)

    return len(errors) == 0, errors


def ensure_repository_exists(runner: utils.ResticRunner, repo_config: Dict[str, Any], dry_run: bool = False) -> bool:
    """Ensure repository exists, initialize if needed.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        dry_run: If True, don't actually initialize

    Returns:
        True if repository exists or was created successfully
    """
    repo_path = utils.get_repo_path(repo_config)
    repo_name = repo_config.get('name', 'unknown')

    # Check if repository exists
    exists, error = runner.check_repo_exists(repo_config)

    if exists:
        print(f"[restic] Repository '{repo_name}' ready at {repo_path}")
        return True

    # Repository doesn't exist - need to initialize
    if "no repository found" in error.lower() or "does not exist" in error.lower():
        print(f"[restic] Repository does not exist, initializing...")

        if dry_run:
            print(f"[restic] [DRY-RUN] Would initialize repository at {repo_path}")
            return True

        # For local repos, ensure parent directory exists
        if not utils.is_rclone_repo(repo_path):
            repo_dir = os.path.dirname(repo_path) if os.path.dirname(repo_path) else repo_path
            if repo_dir and not os.path.exists(repo_dir):
                os.makedirs(repo_dir, exist_ok=True)

        success, stdout, stderr, _ = runner.run(
            ["init"],
            repo_config=repo_config,
            dry_run=dry_run
        )

        if success:
            print(f"[restic] Initialized new repository at {repo_path}")
            return True
        else:
            print(f"[restic] ERROR: Failed to initialize repository: {stderr}")
            return False
    else:
        print(f"[restic] ERROR: Could not access repository: {error}")
        return False


def build_backup_command(
    repo_config: Dict[str, Any],
    source: str
) -> List[str]:
    """Build the restic backup command with all options.

    Args:
        repo_config: Repository configuration dict
        source: Source path to back up

    Returns:
        List of command arguments (without 'restic' prefix)
    """
    cmd = ["backup", source]
    use_wsl = repo_config.get('wsl', False)

    # Add exclude patterns
    for pattern in repo_config.get('exclude', []):
        cmd.extend(["--exclude", pattern])

    # Add exclude files (like .gitignore)
    for exclude_file in repo_config.get('exclude_file', []):
        if use_wsl:
            # For WSL, paths are Linux paths - just include them directly
            # (we can't check existence from Windows for Linux paths)
            cmd.extend(["--exclude-file", exclude_file])
        elif os.path.exists(exclude_file):
            cmd.extend(["--exclude-file", exclude_file])
        else:
            # Also check in source directory
            source_exclude = os.path.join(source, exclude_file)
            if os.path.exists(source_exclude):
                cmd.extend(["--exclude-file", source_exclude])

    # Add exclude-if-present (e.g., .nobackup files)
    for marker in repo_config.get('exclude_if_present', []):
        cmd.extend(["--exclude-if-present", marker])

    # Add VSS flag on Windows if configured
    if sys.platform == "win32" and repo_config.get('use-vss', False):
        cmd.append("--use-fs-snapshot")

    # Add one-file-system flag if configured
    if repo_config.get('one-file-system', False):
        cmd.append("--one-file-system")

    # Add tags if configured
    for tag in repo_config.get('tags', []):
        cmd.extend(["--tag", tag])

    return cmd


def build_forget_command(repo_config: Dict[str, Any], prune: bool = False) -> Optional[List[str]]:
    """Build the restic forget command with retention options.

    Args:
        repo_config: Repository configuration dict
        prune: If True, add --prune flag

    Returns:
        List of command arguments or None if no retention configured
    """
    retention = repo_config.get('retention', {})
    if not retention:
        return None

    cmd = ["forget"]

    # Map retention options to restic flags
    retention_flags = {
        'keep-last': '--keep-last',
        'keep-hourly': '--keep-hourly',
        'keep-daily': '--keep-daily',
        'keep-weekly': '--keep-weekly',
        'keep-monthly': '--keep-monthly',
        'keep-yearly': '--keep-yearly',
        'keep-within': '--keep-within',
        'keep-within-hourly': '--keep-within-hourly',
        'keep-within-daily': '--keep-within-daily',
        'keep-within-weekly': '--keep-within-weekly',
        'keep-within-monthly': '--keep-within-monthly',
        'keep-within-yearly': '--keep-within-yearly',
    }

    for key, flag in retention_flags.items():
        if key in retention:
            cmd.extend([flag, str(retention[key])])

    # Filter by tags if the repo uses tags
    for tag in repo_config.get('tags', []):
        cmd.extend(["--tag", tag])

    if prune:
        cmd.append("--prune")

    return cmd


def get_snapshot_summary(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Get summary of the latest snapshot.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict

    Returns:
        Dict with summary info or None if unavailable:
        {
            'time': '2025-12-11 13:39:03 +1100',
            'short_id': 'abc123ef',
            'paths': ['/path/to/source'],
            'total_files_new': 5,
            'total_bytes_new': 123456,
        }
    """
    # Get latest snapshot info
    success, stdout, stderr, _ = runner.run(
        ["snapshots", "--json", "--latest", "1"],
        repo_config=repo_config
    )

    if not success or not stdout.strip():
        return None

    try:
        snapshots = json.loads(stdout)
        if not snapshots:
            return None

        latest = snapshots[0]
        time_str = latest.get('time', '')
        time_display = utils.format_timestamp_local(time_str) if time_str else 'unknown'

        return {
            'time': time_display,
            'short_id': latest.get('short_id', 'unknown'),
            'paths': latest.get('paths', []),
        }

    except (json.JSONDecodeError, KeyError, IndexError) as e:
        logging.debug(f"Error getting snapshot summary: {e}")
        return None


def run_backup_job(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    scheduled: bool = False,
    dry_run: bool = False,
    do_prune: bool = False,
    force_sync: bool = False,
    skip_backup: bool = False
) -> bool:
    """Runs the backup for a single repository configuration.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        scheduled: If True, running from Task Scheduler (quiet cloud sync)
        dry_run: If True, simulate without making changes
        do_prune: If True, run forget --prune after backup
        force_sync: If True, force sync regardless of interval
        skip_backup: If True, skip backup sources (for prune-only runs)

    Returns:
        True if backup (and cloud sync if configured) succeeded.
    """
    repo_name = repo_config['name']
    sources = repo_config.get('sources', [])
    has_sync = utils.has_sync_destinations(repo_config)
    use_wsl = repo_config.get('wsl', False)
    start_time = time.time()

    # Visual header for repo
    print(f"\n{'='*60}")
    print(f"  {repo_name}")
    print(f"{'='*60}")
    print(f"Repository (to): {utils.get_repo_path(repo_config)}")
    sources_display = ', '.join(f"wsl:{s}" if use_wsl else s for s in sources)
    print(f"Sources (from): {sources_display}")
    if has_sync:
        sync_dests = [utils.RcloneSyncRunner.get_destination_id(d) for d in repo_config.get('sync-to', [])]
        print(f"Sync destinations: {', '.join(sync_dests)}")
    print()

    # 0. Sync from remote sources before backup (if configured)
    if repo_config.get('sync-from'):
        if not sync_from_sources(repo_config, dry_run=dry_run):
            print(f"[WARN] sync-from had errors, continuing with backup...")

    # 1. Ensure repository exists
    if not ensure_repository_exists(runner, repo_config, dry_run):
        print(f"[ERROR] Skipping {repo_name} due to repository error.")
        return False

    # 2. Check if repository is locked by another process
    is_locked, lock_count = runner.is_repo_locked(repo_config)
    if is_locked:
        print(f"[skip] Repository is locked ({lock_count} active lock(s)) - another backup may be running")
        return True  # Return True so it's not counted as a failure

    # Track errors per source
    backup_errors: List[str] = []

    # Skip backup sources if requested (prune-only mode)
    if skip_backup:
        print(f"[info] Skipping backup (--prune only, backup interval not elapsed)")
    else:
        for source in sources:
            # Check if source path exists before trying to back it up
            # (skip check for WSL - Linux paths can't be validated from Windows)
            if not use_wsl and not os.path.exists(source):
                error_msg = f"Source path does not exist: {source}"
                logging.error(f"[restic] {error_msg}")
                backup_errors.append(error_msg)
                continue

            # 2. Create Backup
            print(f"[restic] Backing up {source}...")
            backup_cmd = build_backup_command(repo_config, source)

            success, stdout, stderr, _ = runner.run(
                backup_cmd,
                repo_config=repo_config,
                dry_run=dry_run,
                capture_output=not scheduled  # Show progress in interactive mode
            )

            if not success:
                # Check for partial success (exit code 3 = some files couldn't be read)
                if "incomplete" in stderr.lower() or "warning" in stderr.lower():
                    print(f"[restic] Backup completed with warnings for {source}")
                    print(f"       {stderr.strip()}")
                    # Record partial success
                    if not dry_run:
                        summary = get_snapshot_summary(runner, repo_config)
                        utils.update_backup_status(
                            repo_name, source, success=True,
                            error=f"Completed with warnings: {stderr.strip()[:200]}",
                            snapshot_id=summary.get('short_id') if summary else None
                        )
                else:
                    error_msg = f"Backup failed for {source}: {stderr}"
                    logging.error(f"[restic] {error_msg}")
                    backup_errors.append(error_msg)
                    # Record failure
                    if not dry_run:
                        utils.update_backup_status(repo_name, source, success=False, error=stderr.strip()[:500])
            else:
                print(f"[restic] Backup complete for {source}")

                # Show snapshot summary
                if not dry_run:
                    summary = get_snapshot_summary(runner, repo_config)
                    if summary:
                        print(f"       Snapshot: {summary['short_id']}")
                        print(f"       Time: {summary['time']}")
                        # Record success
                        utils.update_backup_status(
                            repo_name, source, success=True,
                            snapshot_id=summary.get('short_id')
                    )

    # 3. Apply retention policy (forget/prune) if configured
    # Determine if we should prune: either --prune flag or auto-prune interval elapsed
    should_auto_prune, elapsed_seconds, interval_seconds = utils.should_prune(repo_config)
    will_prune = do_prune or should_auto_prune

    # Log prune decision
    if interval_seconds == 0:
        logging.debug(f"[prune] Auto-prune disabled for {repo_name}")
    elif do_prune:
        print(f"[prune] Pruning (--prune flag)")
    elif should_auto_prune:
        if elapsed_seconds is None:
            print(f"[prune] Auto-pruning (never pruned before)")
        else:
            print(f"[prune] Auto-pruning (last prune: {utils.format_duration(elapsed_seconds)} ago)")
    elif elapsed_seconds is not None:
        remaining = interval_seconds - elapsed_seconds
        print(f"[prune] Skipping prune (last: {utils.format_duration(elapsed_seconds)} ago, next in ~{utils.format_duration(remaining)})")

    forget_cmd = build_forget_command(repo_config, prune=will_prune)
    if forget_cmd and not backup_errors:
        action = "Applying retention policy" + (" and pruning" if will_prune else "")
        print(f"[restic] {action}...")

        success, stdout, stderr, _ = runner.run(
            forget_cmd,
            repo_config=repo_config,
            dry_run=dry_run,
            capture_output=True
        )

        if not success:
            print(f"[restic] Warning: Retention policy failed: {stderr}")
            if will_prune:
                utils.update_prune_status(repo_name, success=False, error=stderr)
        else:
            print(f"[restic] Retention policy applied")
            # Update prune status if we actually pruned
            if will_prune and not dry_run:
                utils.update_prune_status(repo_name, success=True)

    # 4. Sync to cloud if configured
    sync_success = True
    if has_sync:
        sync_success = sync_to_cloud(repo_config, runner, scheduled=scheduled, dry_run=dry_run, force_sync=force_sync)

    # Summarize results for this repo
    backup_success = len(backup_errors) == 0 and sync_success

    elapsed = time.time() - start_time
    if backup_success:
        print(f"\n[OK] {repo_name} complete")
    else:
        print(f"\n[FAIL] {repo_name} FAILED")
        if backup_errors:
            print(f"  Backup errors:")
            for err in backup_errors:
                print(f"    - {err}")
        if not sync_success:
            print(f"  Cloud sync failed")
    print(f"[time] Total time: {utils.format_duration(int(elapsed))}")

    return backup_success


def sync_from_sources(repo_config: Dict[str, Any], dry_run: bool = False) -> bool:
    """Sync from remote sources to local destinations before backup.

    Runs rclone sync for each configured sync-from entry.

    Args:
        repo_config: Repository configuration dict
        dry_run: If True, simulate without making changes

    Returns:
        True if all syncs succeeded (or none configured), False if any failed.
    """
    sync_sources = repo_config.get('sync-from', [])
    if not sync_sources:
        return True  # Nothing to do

    all_success = True

    repo_name = repo_config.get('name', 'unknown')

    for sync_config in sync_sources:
        sync_type = sync_config.get('type', 'rclone')
        source = sync_config.get('source', '')
        destination = sync_config.get('destination', '')

        if not source or not destination:
            print(f"[sync-from] ERROR: Missing source or destination in sync-from config")
            utils.update_sync_from_status(repo_name, source or 'unknown', destination or 'unknown', success=False, error="Missing source or destination")
            all_success = False
            continue

        if sync_type != 'rclone':
            print(f"[sync-from] ERROR: Unsupported sync type '{sync_type}' (only 'rclone' supported)")
            utils.update_sync_from_status(repo_name, source, destination, success=False, error=f"Unsupported sync type: {sync_type}")
            all_success = False
            continue

        # Build rclone sync command
        cmd = [utils.RCLONE_EXE, "sync", source, destination]

        # Add any extra args from config
        sync_args = sync_config.get('sync-args', [])
        if sync_args:
            cmd.extend(sync_args)

        # Add progress flag unless in dry-run mode
        if not dry_run:
            cmd.append("--progress")

        print(f"\n[sync-from] Syncing {source} -> {destination}...")

        if dry_run:
            print(f"[sync-from] DRY RUN: Would run: {' '.join(cmd)}")
            continue

        try:
            creation_flags = 0x08000000 if sys.platform == 'win32' else 0
            result = subprocess.run(
                cmd,
                capture_output=False,
                creationflags=creation_flags
            )

            if result.returncode == 0:
                print(f"[sync-from] Sync complete: {source} -> {destination}")
                utils.update_sync_from_status(repo_name, source, destination, success=True)
            else:
                error_msg = f"rclone sync failed with exit code {result.returncode}"
                print(f"[sync-from] ERROR: {error_msg}")
                utils.update_sync_from_status(repo_name, source, destination, success=False, error=error_msg)
                all_success = False

        except FileNotFoundError:
            error_msg = "rclone not found. Please install rclone."
            print(f"[sync-from] ERROR: {error_msg}")
            utils.update_sync_from_status(repo_name, source, destination, success=False, error=error_msg)
            all_success = False
        except Exception as e:
            error_msg = str(e)
            print(f"[sync-from] ERROR: {error_msg}")
            utils.update_sync_from_status(repo_name, source, destination, success=False, error=error_msg)
            all_success = False

    return all_success


def sync_to_cloud(
    repo_config: Dict[str, Any],
    runner: utils.ResticRunner,
    scheduled: bool = False,
    dry_run: bool = False,
    force_sync: bool = False
) -> bool:
    """Sync local repository to all configured destinations using rclone.

    Args:
        repo_config: Repository configuration dict
        runner: ResticRunner instance
        scheduled: If True, quiet mode (no progress output)
        dry_run: If True, simulate without making changes
        force_sync: If True, ignore interval and sync immediately

    Returns:
        True if all syncs succeeded (or were skipped), False if any failed.
    """
    repo_name = repo_config['name']
    sync_destinations = repo_config.get('sync-to', [])

    if not sync_destinations:
        return True  # No destinations configured

    # Get local repo path for syncing
    repo_path = utils.get_repo_path(repo_config)
    if utils.is_rclone_repo(repo_path):
        # If repo is already on cloud, no need to sync
        logging.debug(f"Repository '{repo_name}' is already on cloud, skipping sync")
        return True

    sync_runner = utils.RcloneSyncRunner()
    all_success = True

    for dest_config in sync_destinations:
        dest_id = sync_runner.get_destination_id(dest_config)
        interval_str = dest_config.get('interval', '60m')  # default 1 hour
        interval_seconds = utils.parse_interval(interval_str)

        # Get last sync time for display and interval checking
        elapsed_minutes = None
        dest_status = utils.get_sync_status_for_destination(repo_name, dest_id)
        if dest_status and dest_status.get('success', False):
            last_sync_str = dest_status.get('last_sync')
            if last_sync_str:
                try:
                    last_sync = datetime.fromisoformat(last_sync_str.replace('Z', '+00:00'))
                    now = datetime.now(timezone.utc)
                    elapsed = (now - last_sync).total_seconds()
                    elapsed_minutes = int(elapsed / 60)

                    # Check if we should skip based on interval (unless force_sync)
                    if not force_sync and elapsed < interval_seconds:
                        remaining = int((interval_seconds - elapsed) / 60)
                        print(f"[sync] Skipping {dest_id} (last sync {elapsed_minutes}m ago, next in ~{remaining}m)")
                        continue
                except (ValueError, TypeError):
                    pass

        # Build sync message with optional last sync info
        sync_msg = f"\n[sync] Syncing to {dest_id}..."
        if elapsed_minutes is not None:
            sync_msg = f"\n[sync] Syncing to {dest_id} (last sync {elapsed_minutes}m ago)..."
        print(sync_msg)

        success, error = sync_runner.sync(
            source_path=repo_path,
            dest_config=dest_config,
            quiet=scheduled,
            dry_run=dry_run
        )

        # Update status file
        utils.update_cloud_sync_status(
            repo_name, dest_id, success=success,
            error=error if not success else None
        )

        if success:
            print(f"[sync] Sync to {dest_id} complete.")
        else:
            print(f"[sync] ERROR syncing to {dest_id}: {error}")
            all_success = False

            # Run diagnostics for rclone failures (in interactive mode)
            if not scheduled and dest_id.startswith('rclone:'):
                print(f"\n[sync] Running diagnostics for {dest_id}...")
                diag_lines = utils.diagnose_rclone_issues(dest_id)
                for line in diag_lines:
                    print(line)

    return all_success


def register_backup_task(config: Dict[str, Any]) -> bool:
    """Register this script to run periodically via Windows Task Scheduler."""
    if sys.platform != "win32":
        print("Task Scheduler is only supported on Windows.")
        print("On other platforms, use cron or systemd to schedule backups.")
        return False

    if not utils.is_admin():
        logging.error("Cannot register task - run as Administrator")
        return False

    settings = config.get('settings') or {}
    backup_interval = settings.get('backup_interval_minutes', DEFAULT_BACKUP_INTERVAL_MINUTES)
    script_path = os.path.abspath(__file__)

    return utils.register_scheduled_task(
        task_name=TASK_NAME,
        script_path=script_path,
        interval_minutes=backup_interval,
        run_elevated=True  # Needs admin for VSS
    )


def main():
    parser = argparse.ArgumentParser(description="Automated Restic Backup Script")
    parser.add_argument("--dry-run", action="store_true", help="Simulate commands without executing")
    parser.add_argument("--no-elevation", action="store_true",
                        help="Skip admin elevation check (VSS won't work without admin on Windows)")
    parser.add_argument("--register", action="store_true", help="Register scheduled task only (no backup)")
    parser.add_argument("--no-register", action="store_true",
                        help="Skip auto-registration of scheduled task (still runs with elevation)")
    parser.add_argument("--scheduled", action="store_true",
                        help="Script is being run by scheduler (skip registration checks)")
    parser.add_argument("--prune", action="store_true", help="Force prune now (skips backup if interval not elapsed)")
    parser.add_argument("--repo", type=str, default=None,
                        help="Comma-separated list of repo names to backup now (default: all repos)")
    parser.add_argument("--skip-preflight", action="store_true",
                        help="Skip pre-flight validation checks (not recommended)")
    parser.add_argument("--force", action="store_true",
                        help="Force sync even if interval hasn't elapsed")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="Set logging level (default: INFO)")
    args = parser.parse_args()

    # Configure logging
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)]
    )

    # Register signal handler for clean shutdown on Ctrl-C
    signal.signal(signal.SIGINT, signal_handler)
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, signal_handler)

    # Also register atexit to clean up on normal exit
    atexit.register(cleanup_child_processes)

    # Check admin privileges on Windows (needed for VSS)
    if sys.platform == "win32" and not utils.is_admin():
        if args.dry_run or args.no_elevation:
            if args.no_elevation:
                logging.info("Running without elevation (--no-elevation). VSS snapshots won't work.")
            else:
                logging.warning("Running in dry-run mode without Admin privileges.")
        else:
            logging.error("Administrator privileges required for VSS snapshots and Task Scheduler on Windows.")
            logging.error("Please re-run as Administrator, or use --no-elevation to skip VSS.")
            sys.exit(1)

    # Initialize ResticRunner (loads config)
    runner = utils.ResticRunner()
    config = runner.config

    # Cleanup stale status entries (repos no longer in config)
    all_repo_names = [r['name'] for r in config.get('repositories', [])]
    utils.cleanup_status_file(all_repo_names)

    # Filter repos if --repo is specified
    if args.repo:
        repo_filter = [r.strip() for r in args.repo.split(',')]
        config['repositories'] = [r for r in config.get('repositories', []) if r['name'] in repo_filter]
        if not config.get('repositories'):
            logging.error(f"No matching repositories found for: {args.repo}")
            sys.exit(1)

    # Perform pre-flight checks (unless skipped, registering, or scheduled mode)
    if not args.skip_preflight and not args.register and not args.scheduled:
        preflight_ok, preflight_errors = preflight_checks(config, runner)
        if not preflight_ok:
            print("\n" + "="*60, file=sys.stderr)
            print("PRE-FLIGHT CHECKS FAILED", file=sys.stderr)
            print("="*60, file=sys.stderr)
            for error in preflight_errors:
                print(error, file=sys.stderr)
            print("\nUse --skip-preflight to bypass these checks (not recommended).", file=sys.stderr)
            sys.exit(1)

    if args.register:
        success = register_backup_task(config)
        # Show what repos are configured
        logging.info(f"Configured {len(config.get('repositories', []))} repo(s):")
        for repo in config.get('repositories', []):
            logging.info(f"  {repo['name']}:")
            for src in repo.get('sources', []):
                logging.info(f"    - {src}")
        sys.exit(0 if success else 1)

    # Auto-register if not already registered (only when running as admin on Windows)
    if sys.platform == "win32" and utils.is_admin() and not args.scheduled and not args.no_register and not utils.is_task_registered(TASK_NAME):
        logging.info("Task not registered. Auto-registering scheduled task...")
        if register_backup_task(config):
            logging.info("Auto-registration complete. Continuing with backup...")
        else:
            logging.error("Auto-registration failed. Continuing with backup anyway...")

    # Track overall success across all repos
    overall_success = True
    failed_repos: List[str] = []
    successful_repos: List[str] = []
    skipped_repos: List[str] = []

    for repo in config.get('repositories', []):
        repo_name = repo.get('name', 'unknown')

        # Check if backup interval has elapsed (unless --force)
        # Queries restic directly for latest snapshot time
        do_backup, elapsed_seconds, interval_seconds = utils.should_backup(runner, repo)
        skip_backup_this_repo = False

        if not do_backup and not args.force:
            # If --prune was specified, still process the repo but skip the backup part
            if args.prune:
                skip_backup_this_repo = True
            else:
                remaining = interval_seconds - elapsed_seconds if elapsed_seconds else 0
                print(f"[skip] {repo_name}: backup interval not elapsed (last: {utils.format_duration(elapsed_seconds)} ago, next in ~{utils.format_duration(remaining)})")
                skipped_repos.append(repo_name)
                continue

        backup_success = run_backup_job(
            runner, repo,
            scheduled=args.scheduled,
            dry_run=args.dry_run,
            do_prune=args.prune,
            force_sync=args.force,
            skip_backup=skip_backup_this_repo
        )

        # Note: No need to update backup status - we query restic directly for snapshot times

        if backup_success:
            successful_repos.append(repo_name)
        else:
            failed_repos.append(repo_name)
            overall_success = False

    # Print summary
    print(f"\n{'='*60}")
    print("BACKUP SUMMARY")
    print(f"{'='*60}")
    if successful_repos:
        print(f"Successful: {', '.join(successful_repos)}")
    if skipped_repos:
        print(f"Skipped (interval): {', '.join(skipped_repos)}")
    if failed_repos:
        print(f"Failed: {', '.join(failed_repos)}")
    print(f"{'='*60}")

    # Exit with proper code
    sys.exit(0 if overall_success else 1)


if __name__ == "__main__":
    main()
