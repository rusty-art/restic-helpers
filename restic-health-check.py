#!/usr/bin/env python
"""
restic-health-check.py - Monitor Restic backup health and alert on issues.

Checks that each configured repository has recent backups and alerts via
Windows toast notifications if backups are stale.

Features:
- Configurable staleness threshold per-repo or global
- Windows toast notifications for alerts
- Auto-registers itself to run periodically (3 hours by default)
- Detailed diff view showing recent changes (--details)
- Quiet mode for scheduled runs
- Repository integrity check (--check)

Usage:
    python restic-health-check.py              # Quick check, alert if stale
    python restic-health-check.py --details    # Show recent changes
    python restic-health-check.py --check      # Run repository integrity check
    python restic-health-check.py --register   # Register scheduled task only
    python restic-health-check.py --repo myrepo # Check specific repo only

On first run with admin rights, auto-registers to run every 3 hours.

Requires:
    - restic-helpers.yaml with repository definitions
    - Password configured via yaml, environment variable, or .env file
    - restic CLI installed and in PATH
"""
import os
import sys
import logging
import argparse
import json
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Tuple, Optional

import restic_utils as utils

# Default settings
DEFAULT_HEALTH_CHECK_INTERVAL_MINUTES = 180  # 3 hours
DEFAULT_STALE_MINUTES = 10080  # 7 days
TASK_NAME = "ResticHelperHealthCheck"


def get_latest_snapshot(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Get the latest snapshot for a repository.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict

    Returns:
        Snapshot dict with 'time', 'id', 'short_id', 'paths', etc. or None if no snapshots.
    """
    success, stdout, stderr, _ = runner.run(
        ["snapshots", "--json", "--latest", "1"],
        repo_config=repo_config
    )

    if not success:
        logging.debug(f"Failed to get snapshots: {stderr}")
        return None

    if not stdout.strip():
        return None

    try:
        snapshots = json.loads(stdout)
        if snapshots:
            return snapshots[0]
    except (json.JSONDecodeError, IndexError):
        pass

    return None


def get_snapshot_age_minutes(snapshot: Dict[str, Any]) -> Optional[int]:
    """Calculate the age of a snapshot in minutes.

    Args:
        snapshot: Snapshot dict from restic snapshots --json

    Returns:
        Age in minutes or None if timestamp couldn't be parsed.
    """
    time_str = snapshot.get('time', '')
    if not time_str:
        return None

    try:
        # Parse ISO format timestamp
        if time_str.endswith('Z'):
            snap_time = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
        else:
            snap_time = datetime.fromisoformat(time_str)

        now = datetime.now(timezone.utc)
        age_seconds = (now - snap_time).total_seconds()
        return int(age_seconds / 60)
    except (ValueError, TypeError) as e:
        logging.debug(f"Could not parse snapshot time '{time_str}': {e}")
        return None


def format_age(minutes: int) -> str:
    """Format age in minutes to human-readable string.

    Args:
        minutes: Age in minutes

    Returns:
        String like "2h 30m" or "5d 12h"
    """
    if minutes < 60:
        return f"{minutes}m"
    elif minutes < 1440:  # Less than 1 day
        hours = minutes // 60
        mins = minutes % 60
        return f"{hours}h {mins}m"
    else:
        days = minutes // 1440
        hours = (minutes % 1440) // 60
        return f"{days}d {hours}h"


def check_repository_health(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    stale_minutes: int,
    verbose: bool = False
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Check if a repository has recent backups.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        stale_minutes: Consider stale if no backup within this many minutes
        verbose: If True, include more detail in status message

    Returns:
        Tuple of (is_healthy, status_message, latest_snapshot_or_None)
    """
    repo_name = repo_config.get('name', 'unknown')
    repo_path = utils.get_repo_path(repo_config)

    # Check if repository exists
    exists, error = runner.check_repo_exists(repo_config)
    if not exists:
        return False, f"Repository not accessible: {error}", None

    # Get latest snapshot
    latest = get_latest_snapshot(runner, repo_config)
    if not latest:
        return False, "No snapshots found", None

    # Calculate age
    age_minutes = get_snapshot_age_minutes(latest)
    if age_minutes is None:
        return False, "Could not determine snapshot age", latest

    # Check if stale
    is_healthy = age_minutes <= stale_minutes
    age_str = format_age(age_minutes)

    if is_healthy:
        status = f"OK ({age_str} ago)"
    else:
        status = f"STALE ({age_str} ago, threshold: {format_age(stale_minutes)})"

    if verbose:
        short_id = latest.get('short_id', latest.get('id', 'unknown')[:8])
        paths = ', '.join(latest.get('paths', []))
        status += f" | Snapshot: {short_id} | Paths: {paths}"

    return is_healthy, status, latest


def run_repository_check(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any]
) -> Tuple[bool, str]:
    """Run restic check on a repository.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict

    Returns:
        Tuple of (check_passed, message)
    """
    repo_name = repo_config.get('name', 'unknown')
    print(f"[check] Running integrity check on {repo_name}...")

    success, stdout, stderr, _ = runner.run(
        ["check"],
        repo_config=repo_config,
        capture_output=False  # Show progress
    )

    if success:
        return True, "Repository check passed"
    else:
        return False, f"Repository check failed: {stderr}"


def show_recent_changes(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    num_snapshots: int = 2
) -> None:
    """Show changes between recent snapshots using restic diff.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        num_snapshots: Number of recent snapshots to compare
    """
    repo_name = repo_config.get('name', 'unknown')

    # Get recent snapshots
    success, stdout, stderr, _ = runner.run(
        ["snapshots", "--json", "-n", str(num_snapshots)],
        repo_config=repo_config
    )

    if not success or not stdout.strip():
        print(f"[{repo_name}] Could not get snapshots for diff")
        return

    try:
        snapshots = json.loads(stdout)
        if len(snapshots) < 2:
            print(f"[{repo_name}] Need at least 2 snapshots for diff (found {len(snapshots)})")
            return

        # Diff between oldest and newest of the selected snapshots
        old_id = snapshots[-1].get('short_id', snapshots[-1].get('id', ''))
        new_id = snapshots[0].get('short_id', snapshots[0].get('id', ''))

        print(f"\n[{repo_name}] Changes from {old_id} to {new_id}:")
        print("-" * 60)

        success, stdout, stderr, _ = runner.run(
            ["diff", old_id, new_id],
            repo_config=repo_config,
            capture_output=False
        )

        if not success:
            print(f"Diff failed: {stderr}")

    except (json.JSONDecodeError, IndexError, KeyError) as e:
        print(f"[{repo_name}] Error getting snapshots: {e}")


def get_cloud_sync_status(repo_name: str, repo_config: Dict[str, Any]) -> List[str]:
    """Get cloud sync status for a repository.

    Args:
        repo_name: Name of the repository
        repo_config: Repository configuration dict

    Returns:
        List of status strings for each sync destination.
    """
    sync_destinations = repo_config.get('sync-to', [])
    if not sync_destinations:
        return []

    statuses = []
    for dest_config in sync_destinations:
        dest_id = utils.RcloneSyncRunner.get_destination_id(dest_config)
        dest_status = utils.get_sync_status_for_destination(repo_name, dest_id)

        if dest_status:
            last_sync_str = dest_status.get('last_sync', '')
            success = dest_status.get('success', False)

            if last_sync_str:
                try:
                    last_sync = datetime.fromisoformat(last_sync_str.replace('Z', '+00:00'))
                    now = datetime.now(timezone.utc)
                    age_minutes = int((now - last_sync).total_seconds() / 60)
                    age_str = format_age(age_minutes)

                    if success:
                        statuses.append(f"  {dest_id}: synced {age_str} ago")
                    else:
                        error = dest_status.get('error', 'unknown error')
                        statuses.append(f"  {dest_id}: FAILED {age_str} ago ({error})")
                except (ValueError, TypeError):
                    statuses.append(f"  {dest_id}: unknown status")
            else:
                statuses.append(f"  {dest_id}: never synced")
        else:
            statuses.append(f"  {dest_id}: never synced")

    return statuses


def register_health_check_task(config: Dict[str, Any]) -> bool:
    """Register this script to run periodically via Windows Task Scheduler."""
    if sys.platform != "win32":
        print("Task Scheduler is only supported on Windows.")
        print("On other platforms, use cron or systemd to schedule health checks.")
        return False

    settings = config.get('settings') or {}
    interval = settings.get('health_check_interval_minutes', DEFAULT_HEALTH_CHECK_INTERVAL_MINUTES)
    script_path = os.path.abspath(__file__)

    return utils.register_scheduled_task(
        task_name=TASK_NAME,
        script_path=script_path,
        interval_minutes=interval,
        extra_args=["--scheduled"],
        run_elevated=False  # Health check doesn't need admin
    )


def main():
    parser = argparse.ArgumentParser(description="Restic Backup Health Check")
    parser.add_argument("--details", action="store_true",
                        help="Show detailed information including recent changes")
    parser.add_argument("--check", action="store_true",
                        help="Run repository integrity check (restic check)")
    parser.add_argument("--register", action="store_true",
                        help="Register scheduled task only (no health check)")
    parser.add_argument("--scheduled", action="store_true",
                        help="Running from scheduler (quiet mode, toast on issues)")
    parser.add_argument("--repo", type=str, default=None,
                        help="Comma-separated list of repo names to check (default: all)")
    parser.add_argument("--log-level", default="WARNING",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="Set logging level (default: WARNING)")
    args = parser.parse_args()

    # Configure logging
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format='%(message)s',
        handlers=[logging.StreamHandler(sys.stdout)]
    )

    # Initialize runner
    try:
        runner = utils.ResticRunner()
        config = runner.config
    except SystemExit:
        sys.exit(1)

    # Get settings
    settings = config.get('settings') or {}
    stale_minutes = settings.get('health_check_stale_minutes', DEFAULT_STALE_MINUTES)
    check_mode = settings.get('health_check_mode', 'all')  # 'all' or 'any'

    # Filter repos if specified
    repos = config.get('repositories', [])
    if args.repo:
        repo_filter = [r.strip() for r in args.repo.split(',')]
        repos = [r for r in repos if r.get('name') in repo_filter]
        if not repos:
            print(f"No matching repositories found for: {args.repo}")
            sys.exit(1)

    if args.register:
        success = register_health_check_task(config)
        sys.exit(0 if success else 1)

    # Auto-register if not scheduled and not registered (on Windows)
    if sys.platform == "win32" and not args.scheduled and not utils.is_task_registered(TASK_NAME):
        if utils.is_admin():
            logging.info("Task not registered. Auto-registering scheduled task...")
            register_health_check_task(config)

    # Run health checks
    if not args.scheduled:
        print(f"\nRestic Health Check")
        print(f"Threshold: {format_age(stale_minutes)}")
        print("=" * 60)

    healthy_repos = []
    unhealthy_repos = []
    all_messages = []

    for repo in repos:
        repo_name = repo.get('name', 'unknown')

        is_healthy, status, latest = check_repository_health(
            runner, repo, stale_minutes, verbose=args.details
        )

        if is_healthy:
            healthy_repos.append(repo_name)
            if not args.scheduled:
                print(f"[OK]    {repo_name}: {status}")
        else:
            unhealthy_repos.append(repo_name)
            if not args.scheduled:
                print(f"[WARN]  {repo_name}: {status}")
            all_messages.append(f"{repo_name}: {status}")

        # Show cloud sync status
        if not args.scheduled:
            sync_statuses = get_cloud_sync_status(repo_name, repo)
            for sync_status in sync_statuses:
                print(sync_status)

        # Show details if requested
        if args.details and latest:
            show_recent_changes(runner, repo)

        # Run integrity check if requested
        if args.check:
            check_ok, check_msg = run_repository_check(runner, repo)
            if not check_ok:
                unhealthy_repos.append(f"{repo_name} (check)")
                all_messages.append(f"{repo_name}: {check_msg}")

    # Summary
    if not args.scheduled:
        print("\n" + "=" * 60)
        print(f"Healthy: {len(healthy_repos)}, Unhealthy: {len(unhealthy_repos)}")

    # Alert on issues (toast notification)
    should_alert = False
    if check_mode == 'any' and unhealthy_repos:
        should_alert = True
    elif check_mode == 'all' and len(unhealthy_repos) == len(repos):
        should_alert = True

    if should_alert and args.scheduled:
        # Show toast notification
        title = "Restic Backup Alert"
        if len(unhealthy_repos) == 1:
            message = f"Backup stale: {unhealthy_repos[0]}"
        else:
            message = f"{len(unhealthy_repos)} backups need attention"
        utils.show_toast_notification(title, message)

    sys.exit(0 if not unhealthy_repos else 1)


if __name__ == "__main__":
    main()
