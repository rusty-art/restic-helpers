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
- Fast mode: reads from status file instead of querying restic (~10ms vs ~5s)
- Thorough mode (--thorough): queries restic directly for accurate data

Usage:
    python restic-health-check.py              # Quick check using status file (fast)
    python restic-health-check.py --thorough   # Query restic directly (slower but accurate)
    python restic-health-check.py --details    # Show recent changes (queries restic)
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

# Set from config at runtime
aggregated_dirs: List[str] = []


def parse_restic_diff_line(line: str) -> Optional[Tuple[str, str]]:
    """Parse a restic diff line. Returns (change_type, path) or None.

    Restic diff output format:
        +    /path/to/added/file
        -    /path/to/removed/file
        M    /path/to/modified/file
        T    /path/to/type-changed/file (e.g., file->symlink)
        U    /path/to/unchanged/file (with --metadata)

    Summary lines to ignore (end of diff output):
        Files:           0 new,     2 changed,     0 removed
        Dirs:            0 new,     1 changed,     0 removed
        Data Blobs:      0 new,     0 removed
        Tree Blobs:      7 new,     7 removed
    """
    line = line.strip()
    if not line or len(line) < 2:
        return None

    # Skip summary lines (they contain colons and keywords)
    if ':' in line and any(keyword in line.lower() for keyword in ['files:', 'dirs:', 'blobs:', 'others:']):
        return None

    # Check for change markers at start followed by whitespace and a path
    marker = line[0]
    if marker in ('+', '-', 'M', 'T'):
        # Path starts after marker and whitespace
        rest = line[1:]
        if rest and rest[0] in (' ', '\t'):
            path = rest.strip()
            if path and '/' in path or '\\' in path:  # Must look like a path
                change_type = {
                    '+': 'added',
                    '-': 'removed',
                    'M': 'modified',
                    'T': 'modified'  # Treat type changes as modifications
                }.get(marker)
                return (change_type, path) if change_type else None

    return None


def match_aggregated_dir(path: str) -> Optional[str]:
    """Check if path is in an aggregated directory. Returns dir name or None."""
    for d in aggregated_dirs:
        # Check for directory name in path
        if f'/{d}/' in path or f'\\{d}\\' in path or path.startswith(f'{d}/') or path.startswith(f'{d}\\'):
            return d
        # Also check at end of path (for files named like the directory)
        if f'/{d}' == path[-len(d)-1:] or f'\\{d}' == path[-len(d)-1:]:
            return d
    return None


# Use format_size from restic_utils to avoid duplication
format_size = utils.format_size


def get_repository_size(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any]
) -> Optional[int]:
    """Get actual on-disk repository size in bytes using restic stats --mode raw-data.

    Uses raw-data mode to get the actual deduplicated size stored on disk,
    not the cumulative size across all snapshots (which can be misleading).

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict

    Returns:
        Total on-disk size in bytes, or None if unavailable.
    """
    success, stdout, stderr, _ = runner.run(
        ["stats", "--json", "--mode", "raw-data"],
        repo_config=repo_config
    )

    if not success:
        return None

    try:
        stats = json.loads(stdout)
        # restic stats returns total_size for the repository
        return stats.get('total_size', 0)
    except (json.JSONDecodeError, KeyError):
        return None


def format_timestamp(time_str: str, use_utc: bool = False) -> str:
    """Format a timestamp string for display.

    Args:
        time_str: ISO format timestamp string
        use_utc: If True, show UTC time. If False, show local time.

    Returns:
        Formatted timestamp string.
    """
    if not time_str:
        return ""

    try:
        if time_str.endswith('Z'):
            dt = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
        else:
            dt = datetime.fromisoformat(time_str)

        if use_utc:
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        else:
            return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return time_str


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
        # --latest 1 returns one snapshot per path/host group, unordered
        return utils.newest_snapshot(json.loads(stdout))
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
        status = f"OK (queried, backup {age_str} ago)"
    else:
        status = f"STALE (queried, backup {age_str} ago, threshold: {format_age(stale_minutes)})"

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

    # --json (restic >= 0.18) gives a structured summary: error count, broken
    # packs and restic's own repair suggestions. Older restic ignores the
    # summary parse and we fall back to the exit code + stderr.
    success, stdout, stderr, _ = runner.run(
        ["check", "--json"],
        repo_config=repo_config,
        capture_output=True
    )

    summary = utils.parse_check_json_output(stdout)
    if summary is not None:
        passed, message = utils.format_check_result(summary)
        if passed and success:
            return True, message
        detail = stderr.strip()
        return False, f"{message}: {detail}" if detail else message

    if success:
        return True, "Repository check passed"
    return False, f"Repository check failed: {stderr.strip()}"


def show_recent_changes(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    num_snapshots: int = 5,
    use_utc: bool = False,
    max_files: int = 10
) -> Optional[int]:
    """Show detailed snapshot history with changes using restic diff.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        num_snapshots: Number of recent snapshots to show
        use_utc: If True, show times in UTC
        max_files: Maximum number of changed files to show per snapshot

    Returns:
        Repository disk size in bytes, or None if unavailable.
    """
    repo_name = repo_config.get('name', 'unknown')
    repo_path = utils.get_repo_path(repo_config)

    # Get and display repository size
    repo_size = get_repository_size(runner, repo_config)

    # Get recent snapshots
    success, stdout, stderr, _ = runner.run(
        ["snapshots", "--json", "--latest", str(num_snapshots)],
        repo_config=repo_config
    )

    if not success or not stdout.strip():
        print(f"\n[{repo_name}] Could not get snapshots for diff")
        return repo_size

    try:
        snapshots = json.loads(stdout)
        if not snapshots:
            print(f"\n[{repo_name}] No snapshots found")
            return

        # Sort snapshots newest first (by time descending)
        def snap_timestamp(snap):
            """Convert snapshot time to Unix timestamp for reliable sorting."""
            time_str = snap.get('time', '')
            try:
                if time_str.endswith('Z'):
                    return datetime.fromisoformat(time_str.replace('Z', '+00:00')).timestamp()
                return datetime.fromisoformat(time_str).timestamp()
            except (ValueError, TypeError):
                return 0
        snapshots.sort(key=snap_timestamp, reverse=True)

        total_count = len(snapshots)
        # Print header with separator line FIRST
        print(f"\n{'─' * 60}")
        print(f"[{repo_name}] {repo_path}")
        if repo_size is not None:
            print(f"  Disk Usage: {format_size(repo_size)}")
        print(f"  Latest {total_count} Snapshots:")
        print(f"{'─' * 60}")

        # Show each snapshot with optional diff to previous
        for i, snap in enumerate(snapshots):
            snap_id = snap.get('short_id', snap.get('id', '')[:8])
            time_str = snap.get('time', '')
            paths = ', '.join(snap.get('paths', []))
            formatted_time = format_timestamp(time_str, use_utc)

            print(f"  [{snap_id}] {formatted_time}")
            print(f"    Paths: {paths}")

            # If there's a previous snapshot, show diff
            if i < len(snapshots) - 1:
                prev_snap = snapshots[i + 1]
                prev_id = prev_snap.get('short_id', prev_snap.get('id', '')[:8])

                # Run diff between previous and current
                success_diff, diff_stdout, diff_stderr, _ = runner.run(
                    ["diff", prev_id, snap_id],
                    repo_config=repo_config,
                    capture_output=True
                )

                if success_diff and diff_stdout.strip():
                    # First pass: count all changes
                    total_counts = {'added': 0, 'removed': 0, 'modified': 0}
                    parsed_changes = []
                    for line in diff_stdout.strip().split('\n'):
                        parsed = parse_restic_diff_line(line)
                        if parsed:
                            change_type, fpath = parsed
                            total_counts[change_type] += 1
                            parsed_changes.append((change_type, fpath))

                    # Only print if we have actual changes
                    if sum(total_counts.values()) > 0:
                        print("    Changes:")
                        files_shown = 0
                        truncated = False
                        current_agg_dir = None
                        agg_counts = {'added': 0, 'removed': 0, 'modified': 0}

                        def print_agg_summary(agg_dir, counts):
                            """Print aggregated summary for a directory."""
                            if sum(counts.values()) > 0:
                                symbols = {'added': '+', 'modified': 'M', 'removed': '-'}
                                summary = ', '.join(f"{symbols[k]}{v}" for k, v in counts.items() if v)
                                print(f"      * {agg_dir}/* ({summary})")

                        for change_type, fpath in parsed_changes:
                            # Skip printing if truncated (but keep counting)
                            if truncated:
                                continue

                            agg_dir = match_aggregated_dir(fpath)
                            if agg_dir:
                                # Handle aggregated directory
                                if current_agg_dir and current_agg_dir != agg_dir:
                                    print_agg_summary(current_agg_dir, agg_counts)
                                    agg_counts = {'added': 0, 'removed': 0, 'modified': 0}
                                current_agg_dir = agg_dir
                                agg_counts[change_type] += 1
                            else:
                                # Non-aggregated file
                                if current_agg_dir:
                                    print_agg_summary(current_agg_dir, agg_counts)
                                    current_agg_dir = None
                                    agg_counts = {'added': 0, 'removed': 0, 'modified': 0}

                                if files_shown < max_files:
                                    symbol = {'added': '+', 'removed': '-', 'modified': 'M'}
                                    print(f"      {symbol.get(change_type, '?')} {fpath}")
                                    files_shown += 1
                                else:
                                    truncated = True

                        # Print any remaining aggregated summary
                        if current_agg_dir and not truncated:
                            print_agg_summary(current_agg_dir, agg_counts)

                        if truncated:
                            print(f"      ... (truncated after {max_files} files)")

                        summary = f"added {total_counts['added']}, modified {total_counts['modified']}, removed {total_counts['removed']}"
                        print(f"    Total: {summary}")
                    else:
                        print("    No changes")
                else:
                    print("    No changes")
            else:
                # Oldest snapshot shown - no previous to compare
                # Try to get file count for this snapshot (useful for initial backup)
                success_ls, ls_stdout, _, _ = runner.run(
                    ["ls", "--json", snap_id],
                    repo_config=repo_config,
                    capture_output=True
                )
                if success_ls and ls_stdout.strip():
                    # Count non-directory entries
                    file_count = sum(1 for line in ls_stdout.strip().split('\n')
                                    if line.strip() and '"type":"file"' in line)
                    dir_count = sum(1 for line in ls_stdout.strip().split('\n')
                                   if line.strip() and '"type":"dir"' in line)
                    print(f"    (oldest snapshot: {file_count} files, {dir_count} dirs)")
                else:
                    print("    (oldest snapshot shown)")

            print()

        return repo_size

    except (json.JSONDecodeError, IndexError, KeyError) as e:
        print(f"[{repo_name}] Error getting snapshots: {e}")
        return repo_size


def check_recent_snapshots(
    runner: utils.ResticRunner,
    config: Dict[str, Any],
    lookback_minutes: int,
    repo_filter: Optional[List[str]] = None
) -> Tuple[List[Dict], List[Dict], Dict]:
    """Check snapshots within the lookback window, returning all snapshots and status.

    Args:
        runner: ResticRunner instance
        config: Full config dict
        lookback_minutes: How far back to look for snapshots
        repo_filter: Optional list of repo names to check

    Returns:
        Tuple of (failures, all_snapshots, repo_status)
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=lookback_minutes)
    all_snapshots = []
    repo_status = {}

    repos = config.get('repositories', [])
    if repo_filter:
        repos = [r for r in repos if r.get('name') in repo_filter]

    for repo in repos:
        repo_name = repo.get('name', 'unknown')
        repo_status[repo_name] = {'last_backup': None, 'error': None, 'snapshots_in_window': 0}

        success, stdout, stderr, _ = runner.run(
            ["snapshots", "--json"],
            repo_config=repo
        )

        if not success:
            error_msg = stderr or "Could not list snapshots"
            repo_status[repo_name]['error'] = error_msg
            continue

        try:
            snapshots = json.loads(stdout) if stdout.strip() else []

            for snap in snapshots:
                time_str = snap.get('time', '')
                if not time_str:
                    continue

                if time_str.endswith('Z'):
                    snap_time = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
                else:
                    snap_time = datetime.fromisoformat(time_str)

                if repo_status[repo_name]['last_backup'] is None or snap_time > repo_status[repo_name]['last_backup']:
                    repo_status[repo_name]['last_backup'] = snap_time

                if snap_time < cutoff:
                    continue

                source_paths = snap.get('paths', ['unknown'])
                repo_status[repo_name]['snapshots_in_window'] += 1

                all_snapshots.append({
                    'repo': repo_name,
                    'time': snap_time,
                    'source': ', '.join(source_paths),
                    'short_id': snap.get('short_id', snap.get('id', '')[:8])
                })

        except json.JSONDecodeError:
            repo_status[repo_name]['error'] = "Could not parse snapshot list"
        except Exception as e:
            repo_status[repo_name]['error'] = str(e)

    return [], all_snapshots, repo_status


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


def check_cloud_sync_failures(
    config: Dict[str, Any],
    stale_threshold_minutes: int,
    repo_filter: Optional[List[str]] = None
) -> Tuple[List[Dict], List[Dict]]:
    """Check cloud sync status for all repositories.

    Args:
        config: Full configuration dict
        stale_threshold_minutes: Threshold for considering syncs stale
        repo_filter: Optional list of repo names to check

    Returns:
        Tuple of (failures, stale_syncs) where each is a list of dicts.
    """
    cloud_status = utils.load_cloud_sync_status()
    if not cloud_status:
        return [], []

    now = datetime.now(timezone.utc)
    threshold = now - timedelta(minutes=stale_threshold_minutes)

    failures = []
    stale_syncs = []

    for repo in config.get('repositories', []):
        repo_name = repo.get('name', 'unknown')
        if repo_filter and repo_name not in repo_filter:
            continue

        for dest_config in repo.get('sync-to', []):
            dest_id = utils.RcloneSyncRunner.get_destination_id(dest_config)
            key = f"{repo_name}:{dest_id}"

            if key not in cloud_status:
                continue

            dest_status = cloud_status[key]

            # Check for sync failures
            if not dest_status.get('success', True):
                failures.append({
                    'repo': repo_name,
                    'dest_id': dest_id,
                    'error': dest_status.get('error', 'Unknown error'),
                    'last_sync': dest_status.get('last_sync')
                })
            else:
                # Check for stale syncs
                last_sync_str = dest_status.get('last_sync')
                if last_sync_str:
                    try:
                        last_sync = datetime.fromisoformat(last_sync_str.replace('Z', '+00:00'))
                        if last_sync < threshold:
                            stale_syncs.append({
                                'repo': repo_name,
                                'dest_id': dest_id,
                                'last_sync': last_sync
                            })
                    except (ValueError, TypeError):
                        pass

    return failures, stale_syncs


def check_prune_errors(config: Dict[str, Any], repo_filter: Optional[List[str]] = None) -> List[Dict]:
    """Check for prune errors in the status file.

    Args:
        config: Full configuration dict
        repo_filter: Optional list of repo names to check

    Returns:
        List of dicts with prune error info.
    """
    status = utils._load_status_file()
    prune_status = status.get('prune', {})
    errors = []

    for repo in config.get('repositories', []):
        repo_name = repo.get('name', 'unknown')
        if repo_filter and repo_name not in repo_filter:
            continue

        repo_prune = prune_status.get(repo_name, {})
        if repo_prune and not repo_prune.get('success', True):
            errors.append({
                'repo': repo_name,
                'error': repo_prune.get('error', 'Unknown error'),
                'last_prune': repo_prune.get('last_prune')
            })

    return errors


def check_backup_errors(repo_filter: Optional[List[str]] = None) -> List[Dict]:
    """Check for backup errors in the status file.

    Args:
        repo_filter: Optional list of repo names to check

    Returns:
        List of dicts with backup error info.
    """
    errors = utils.get_all_backup_errors()
    if repo_filter:
        errors = [e for e in errors if e.get('repo') in repo_filter]
    return errors


def check_sync_from_errors(config: Dict[str, Any], repo_filter: Optional[List[str]] = None) -> List[Dict]:
    """Check for sync-from errors in the status file.

    Only reports errors whose repo/source/destination combo is still present
    in the config. Entries left behind by a removed or disabled sync-from can
    never be overwritten by a later success, so they are ignored rather than
    alerted on forever.

    Args:
        config: Full configuration dict
        repo_filter: Optional list of repo names to check

    Returns:
        List of dicts with sync-from error info.
    """
    # Reconstruct status-file keys from config (sources may contain ':', so
    # comparing raw keys is unambiguous where parsed source/destination isn't)
    configured_keys = set()
    for repo in config.get('repositories', []):
        repo_name = repo.get('name', 'unknown')
        for sync in repo.get('sync-from', []):
            configured_keys.add(
                f"{repo_name}:{sync.get('source', '')}:{sync.get('destination', '')}"
            )

    errors = [e for e in utils.get_sync_from_errors() if e.get('key') in configured_keys]
    if repo_filter:
        errors = [e for e in errors if e.get('repo') in repo_filter]
    return errors


def diagnose_rclone_issues(dest_id: str) -> List[str]:
    """Run rclone diagnostics when sync failures are detected.

    This is a wrapper that calls the shared function in restic_utils.

    Args:
        dest_id: Destination ID like "rclone:onedrive:mybackups/..."

    Returns:
        List of diagnostic messages.
    """
    return utils.diagnose_rclone_issues(dest_id)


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
        run_elevated=False  # Health check doesn't need admin
    )


def main():
    parser = argparse.ArgumentParser(
        description="Restic Backup Health Check & Status Viewer",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python restic-health-check.py                  Fast check using status file (default)
  python restic-health-check.py --thorough       Query restic directly (slower but accurate)
  python restic-health-check.py --details        Show detailed snapshot history
  python restic-health-check.py --no-toast       Print result instead of toast
  python restic-health-check.py --test           Show fake failure to test notifications
  python restic-health-check.py --register       Register scheduled task only
"""
    )
    # Actions
    parser.add_argument("-d", "--details", action="store_true",
                        help="Show detailed snapshot history")
    parser.add_argument("--check", action="store_true",
                        help="Run repository integrity check (restic check)")
    parser.add_argument("--test", action="store_true",
                        help="Show fake failure notification to test toast works")
    parser.add_argument("--register", action="store_true",
                        help="Register scheduled task only (no health check)")

    # Options for --details
    parser.add_argument("-n", "--last", type=int, default=5,
                        help="Number of recent snapshots to show (default: 5)")
    parser.add_argument("-z", "--zulu", action="store_true",
                        help="Show times in UTC (Zulu) instead of local time")
    parser.add_argument("--max-files", type=int, default=10,
                        help="Maximum number of changed files to show per snapshot (default: 10)")

    # Options for health check
    parser.add_argument("--scheduled", action="store_true",
                        help="Running from scheduler (use toast notifications, silent when healthy)")
    parser.add_argument("--no-toast", action="store_true",
                        help="Print warnings instead of toast notification")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Show detailed status of each repo checked (during health check)")
    parser.add_argument("--thorough", action="store_true",
                        help="Query restic directly instead of using cached status (slower but more accurate)")

    # Common options
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--all", dest="mode", action="store_const", const="all",
                           help="Warn only if ALL repos are stale (default)")
    mode_group.add_argument("--any", dest="mode", action="store_const", const="any",
                           help="Warn if ANY repo is stale")
    parser.set_defaults(mode=None)  # Will use config setting or 'all'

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
    # Use CLI mode if specified, otherwise fall back to config setting
    check_mode = args.mode or settings.get('health_check_mode', 'all')

    # Load aggregate directories (strip trailing slashes for matching)
    global aggregated_dirs
    raw_aggregate = settings.get('aggregate', [])
    aggregated_dirs = [d.rstrip('/\\') for d in raw_aggregate]

    # Filter repos if specified
    repos = config.get('repositories', [])
    if args.repo:
        repo_filter = [r.strip() for r in args.repo.split(',')]
        repos = [r for r in repos if r.get('name') in repo_filter]
        if not repos:
            print(f"No matching repositories found for: {args.repo}")
            sys.exit(1)

    # Test mode - show fake failure toast
    if args.test:
        message = "test-repo: simulated failure reason"
        if args.no_toast:
            print("Restic Backup Failed (TEST)")
            print(message)
        else:
            utils.show_toast_notification("[FAIL] Restic Backup Failed (TEST)", message)
        sys.exit(0)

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
    repo_sizes = []  # Track (repo_name, size) for summary

    # Pre-fetch verbose data if needed (to avoid redundant queries per-repo)
    check_interval = settings.get('health_check_interval_minutes', DEFAULT_HEALTH_CHECK_INTERVAL_MINUTES)
    verbose_data = None
    if args.verbose and not args.scheduled:
        repo_filter_list = [r.strip() for r in args.repo.split(',')] if args.repo else None
        _, all_snapshots, repo_status = check_recent_snapshots(runner, config, check_interval, repo_filter_list)
        verbose_data = (all_snapshots, repo_status)

    for repo in repos:
        repo_name = repo.get('name', 'unknown')

        # Use fast status file check by default, unless --thorough or --details
        use_fast_check = not args.thorough and not args.details and not args.check
        used_fallback = False

        if use_fast_check:
            # Try fast check from status file first
            # Pass sources for fallback to change_checks when backup entry is missing
            repo_sources = repo.get('sources', [])
            is_healthy, status, latest = utils.get_repository_health_from_status(
                repo_name, stale_minutes, sources=repo_sources
            )

            # If no status data available, fall back to restic query
            if latest is None:
                used_fallback = True
                is_healthy, status, latest = check_repository_health(
                    runner, repo, stale_minutes, verbose=args.details
                )
        else:
            # --thorough or --details: query restic directly
            is_healthy, status, latest = check_repository_health(
                runner, repo, stale_minutes, verbose=args.details
            )

        if is_healthy:
            healthy_repos.append(repo_name)
            if not args.scheduled:
                fallback_marker = " (queried)" if used_fallback else ""
                print(f"[OK]    {repo_name}: {status}{fallback_marker}")
        else:
            unhealthy_repos.append(repo_name)
            if not args.scheduled:
                fallback_marker = " (queried)" if used_fallback else ""
                print(f"[WARN]  {repo_name}: {status}{fallback_marker}")
            all_messages.append(f"{repo_name}: {status}")

        # Verbose mode - show recent snapshots for this repo (inline)
        if args.verbose and not args.scheduled and verbose_data:
            all_snapshots, repo_status = verbose_data
            now = datetime.now(timezone.utc)

            if repo_name in repo_status:
                rs = repo_status[repo_name]
                if rs.get('error'):
                    print(f"        Error: {rs['error']}")
                else:
                    repo_snaps = [s for s in all_snapshots if s['repo'] == repo_name]
                    repo_snaps.sort(key=lambda x: x['time'], reverse=True)

                    if repo_snaps:
                        print(f"        {len(repo_snaps)} snapshot(s) in last {check_interval} min:")
                        for snap in repo_snaps[:5]:  # Show max 5 in inline view
                            local_time = snap['time'].astimezone().strftime("%H:%M")
                            print(f"          [{local_time}] {snap['short_id']}")
                        if len(repo_snaps) > 5:
                            print(f"          ... and {len(repo_snaps) - 5} more")

        # Show cloud sync status
        if not args.scheduled:
            sync_statuses = get_cloud_sync_status(repo_name, repo)
            for sync_status in sync_statuses:
                print(sync_status)

        # Show details if requested
        if args.details and latest:
            size = show_recent_changes(runner, repo, num_snapshots=args.last, use_utc=args.zulu, max_files=args.max_files)
            if size is not None:
                repo_sizes.append((repo_name, size))

        # Run integrity check if requested
        if args.check:
            check_ok, check_msg = run_repository_check(runner, repo)
            if not check_ok:
                unhealthy_repos.append(f"{repo_name} (check)")
                all_messages.append(f"{repo_name}: {check_msg}")

    # Disk usage summary (only if --details was used and we have sizes)
    if repo_sizes and not args.scheduled:
        print(f"\n{'='*20} Disk Usage Summary {'='*20}")
        total_size = 0
        for name, size in repo_sizes:
            print(f"  {name}: {format_size(size)}")
            total_size += size
        if len(repo_sizes) > 1:
            print(f"  {'-'*30}")
            print(f"  Total: {format_size(total_size)}")

    # Check for cloud sync failures and stale syncs
    repo_filter_list = [r.strip() for r in args.repo.split(',')] if args.repo else None
    cloud_failures, stale_syncs = check_cloud_sync_failures(config, stale_minutes, repo_filter_list)

    # Check for prune errors
    prune_errors = check_prune_errors(config, repo_filter_list)

    # Check for backup errors (from status file)
    backup_errors = check_backup_errors(repo_filter_list)

    # Check for sync-from errors
    sync_from_errors = check_sync_from_errors(config, repo_filter_list)

    # Check if backup schedule stopped (no recent backups within health check interval)
    # Use cached data in fast mode, query restic in thorough mode
    schedule_stopped = False
    most_recent_backup = None

    if args.thorough:
        # Thorough mode: query restic directly for each repo
        for repo in repos:
            latest = get_latest_snapshot(runner, repo)
            if latest:
                age = get_snapshot_age_minutes(latest)
                if age is not None:
                    snap_time = datetime.now(timezone.utc) - timedelta(minutes=age)
                    if most_recent_backup is None or snap_time > most_recent_backup:
                        most_recent_backup = snap_time
    else:
        # Fast mode: use status file data (per-repo keys)
        status = utils._load_status_file()
        backup_status = status.get('backup', {})
        for repo in repos:
            repo_name = repo.get('name', 'unknown')
            # Look up by repo name (per-repo status, not per-source)
            val = backup_status.get(repo_name)
            if val:
                last_backup_str = val.get('last_backup')
                if last_backup_str:
                    try:
                        last_backup = datetime.fromisoformat(last_backup_str.replace('Z', '+00:00'))
                        if most_recent_backup is None or last_backup > most_recent_backup:
                            most_recent_backup = last_backup
                    except (ValueError, TypeError):
                        pass

    if most_recent_backup is not None:
        minutes_since = (datetime.now(timezone.utc) - most_recent_backup).total_seconds() / 60
        if minutes_since > check_interval:
            schedule_stopped = True

    # Summary
    if not args.scheduled:
        print("\n" + "=" * 60)
        print(f"Healthy: {len(healthy_repos)}, Unhealthy: {len(unhealthy_repos)}")
        if backup_errors:
            print(f"Backup errors: {len(backup_errors)}")
        if sync_from_errors:
            print(f"Sync-from errors: {len(sync_from_errors)}")
        if cloud_failures:
            print(f"Cloud sync failures: {len(cloud_failures)}")
        if prune_errors:
            print(f"Prune errors: {len(prune_errors)}")

    # Determine output mode: use toast when scheduled (unless --no-toast)
    use_toast = args.scheduled and not args.no_toast

    # Alert: Schedule stopped
    if schedule_stopped and most_recent_backup:
        hours_ago = minutes_since / 60
        age_str = f"{hours_ago / 24:.1f} days" if hours_ago >= 24 else f"{hours_ago:.1f} hours"
        # Include affected repos in the message
        if unhealthy_repos:
            if len(unhealthy_repos) <= 2:
                repos_str = ", ".join(unhealthy_repos)
            else:
                repos_str = f"{unhealthy_repos[0]}, {unhealthy_repos[1]} +{len(unhealthy_repos)-2} more"
            sched_msg = f"Last: {age_str} ago. Stale: {repos_str}"
        else:
            sched_msg = f"Backups not running! Last: {age_str} ago"
        if use_toast:
            utils.show_toast_notification("[WARN] Backup Schedule Stopped", sched_msg)
        elif not args.scheduled:
            print(f"\n[WARN] Backup Schedule Warning: {sched_msg}")

    # Alert: Stale repos
    should_alert = False
    if check_mode == 'any' and unhealthy_repos:
        should_alert = True
    elif check_mode == 'all' and len(unhealthy_repos) == len(repos):
        should_alert = True

    if should_alert:
        title = "Restic Backup Alert"
        if len(unhealthy_repos) == 1:
            message = f"Backup stale: {unhealthy_repos[0]}"
        elif len(unhealthy_repos) <= 3:
            message = f"Stale: {', '.join(unhealthy_repos)}"
        else:
            message = f"Stale: {', '.join(unhealthy_repos[:2])} +{len(unhealthy_repos)-2} more"

        if use_toast:
            utils.show_toast_notification(title, message)
        elif args.scheduled:
            print(f"{title}: {message}")

    # Alert: Cloud sync failures
    if cloud_failures:
        if len(cloud_failures) == 1:
            f = cloud_failures[0]
            sync_msg = f"{f['repo']}: {f['error']}"
        else:
            sync_msg = "; ".join(f"{f['repo']}: {f['error']}" for f in cloud_failures)

        if use_toast:
            utils.show_toast_notification(f"[FAIL] Cloud Sync Failed ({len(cloud_failures)})", sync_msg)
        elif not args.scheduled:
            print(f"\n[FAIL] Cloud Sync Failed ({len(cloud_failures)})")
            print(sync_msg)
            for f in cloud_failures:
                print(f"  - {f['repo']}: {f['error']} ({f['dest_id']})")

            # Run diagnostics for rclone failures
            seen_dests = set()
            for f in cloud_failures:
                dest_id = f['dest_id']
                if dest_id.startswith('rclone:') and dest_id not in seen_dests:
                    seen_dests.add(dest_id)
                    print(f"\nDiagnostics for {dest_id}:")
                    diag_lines = diagnose_rclone_issues(dest_id)
                    for line in diag_lines:
                        print(line)

    # Alert: Stale syncs (only if no outright failures)
    if stale_syncs and not cloud_failures:
        if len(stale_syncs) == 1:
            s = stale_syncs[0]
            age = datetime.now(timezone.utc) - s['last_sync']
            days = age.days
            sync_msg = f"{s['repo']}: no sync in {days} days"
        elif len(stale_syncs) <= 3:
            sync_msg = "Stale: " + ", ".join(s['repo'] for s in stale_syncs)
        else:
            sync_msg = f"Stale: {stale_syncs[0]['repo']}, {stale_syncs[1]['repo']} +{len(stale_syncs)-2} more"

        if use_toast:
            utils.show_toast_notification("[WARN] Cloud Sync Warning", sync_msg)
        elif not args.scheduled:
            print(f"\n[WARN] Cloud Sync Warning: {sync_msg}")

    # Alert: Prune errors
    if prune_errors:
        if len(prune_errors) == 1:
            e = prune_errors[0]
            prune_msg = f"{e['repo']}: {e['error']}"
        elif len(prune_errors) <= 3:
            prune_msg = "Repos: " + ", ".join(e['repo'] for e in prune_errors)
        else:
            prune_msg = f"Repos: {prune_errors[0]['repo']}, {prune_errors[1]['repo']} +{len(prune_errors)-2} more"

        if use_toast:
            utils.show_toast_notification("[WARN] Prune Error", prune_msg)
        elif not args.scheduled:
            print(f"\n[WARN] Prune Error: {prune_msg}")
            for e in prune_errors:
                print(f"  - {e['repo']}: {e['error']}")

    # Alert: Backup errors
    if backup_errors:
        if len(backup_errors) == 1:
            e = backup_errors[0]
            backup_msg = f"{e['repo']}: {e['error']}"
        elif len(backup_errors) <= 3:
            backup_msg = "Failed: " + ", ".join(e['repo'] for e in backup_errors)
        else:
            backup_msg = f"Failed: {backup_errors[0]['repo']}, {backup_errors[1]['repo']} +{len(backup_errors)-2} more"

        if use_toast:
            utils.show_toast_notification(f"[FAIL] Backup Failed ({len(backup_errors)})", backup_msg)
        elif not args.scheduled:
            print(f"\n[FAIL] Backup Errors ({len(backup_errors)})")
            for e in backup_errors:
                print(f"  - {e['repo']}: {e['error']}")

    # Alert: Sync-from errors
    if sync_from_errors:
        if len(sync_from_errors) == 1:
            e = sync_from_errors[0]
            sync_from_msg = f"{e['repo']}: {e['error']}"
        elif len(sync_from_errors) <= 3:
            sync_from_msg = "Failed: " + ", ".join(e['repo'] for e in sync_from_errors)
        else:
            sync_from_msg = f"Failed: {sync_from_errors[0]['repo']}, {sync_from_errors[1]['repo']} +{len(sync_from_errors)-2} more"

        if use_toast:
            utils.show_toast_notification(f"[FAIL] Sync-from Failed ({len(sync_from_errors)})", sync_from_msg)
        elif not args.scheduled:
            print(f"\n[FAIL] Sync-from Errors ({len(sync_from_errors)})")
            for e in sync_from_errors:
                print(f"  - {e['repo']} ({e.get('source', 'unknown')} -> {e.get('destination', 'unknown')}): {e['error']}")

    # Determine exit code
    has_issues = unhealthy_repos or cloud_failures or prune_errors or stale_syncs or schedule_stopped or backup_errors or sync_from_errors
    sys.exit(1 if has_issues else 0)


if __name__ == "__main__":
    main()
