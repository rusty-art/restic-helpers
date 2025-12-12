#!/usr/bin/env python
"""
restic-find-files.py - Search for files across Restic backup snapshots.

Uses restic's native 'find' command to search for files by pattern across
all snapshots in configured repositories. Restic handles the search natively
which makes this simpler than some other backup tools.

Features:
- Pattern matching using restic's find (glob patterns)
- Search across multiple repositories
- Optional snapshot filtering by date range
- Can restore found files directly
- Cross-platform support

Pattern Syntax (restic find):
    *        Matches any characters (zero or more)
    ?        Matches exactly one character
    [abc]    Matches one character from the set
    [a-z]    Matches one character in the range

Usage:
    python restic-find-files.py "*.py"                # Find all .py files
    python restic-find-files.py "report*.pdf"         # Find PDFs starting with 'report'
    python restic-find-files.py "*.doc" --repo myrepo # Search specific repo
    python restic-find-files.py "*.txt" --newer 7d    # Files from snapshots within 7 days
    python restic-find-files.py "config.yaml" --restore ~/Downloads  # Restore to directory

Requires:
    - restic-helpers.yaml with repository definitions
    - Password configured via yaml, environment variable, or .env file
    - restic CLI installed and in PATH

Note: restic's mount command doesn't work on Windows.
Use --restore to extract files instead.
"""
import os
import sys
import logging
import argparse
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional

import restic_utils as utils

# Exit codes
EXIT_SUCCESS = 0
EXIT_TOOL_ERROR = 1
EXIT_CONFIG_ERROR = 2
EXIT_NO_RESULTS = 3


def parse_duration(duration_str: str) -> timedelta:
    """Parse a duration string to timedelta.

    Supports: 7d (days), 24h (hours), 30m (minutes), or plain numbers (days).

    Args:
        duration_str: Duration string like "7d", "24h", "30m", or "7"

    Returns:
        timedelta object
    """
    if not duration_str:
        return timedelta(days=365*10)  # Default: effectively no limit

    duration_str = duration_str.strip().lower()

    if duration_str.endswith('d'):
        return timedelta(days=int(duration_str[:-1]))
    elif duration_str.endswith('h'):
        return timedelta(hours=int(duration_str[:-1]))
    elif duration_str.endswith('m'):
        return timedelta(minutes=int(duration_str[:-1]))
    else:
        return timedelta(days=int(duration_str))


def find_in_repo(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    pattern: str,
    newer_than: Optional[timedelta] = None,
    long_format: bool = False,
    verbose: bool = False
) -> List[Dict[str, Any]]:
    """Search for files in a repository using restic find.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        pattern: Search pattern (glob)
        newer_than: Only search snapshots newer than this timedelta
        long_format: If True, include size and modification time
        verbose: If True, show more details

    Returns:
        List of match dicts with 'repo', 'snapshot', 'path', etc.
    """
    repo_name = repo_config.get('name', 'unknown')

    if verbose:
        print(f"  Searching in {repo_name}...")

    # Build find command
    cmd = ["find", "--json"]

    # Add snapshot filter if specified
    if newer_than:
        cutoff = datetime.now(timezone.utc) - newer_than
        # Restic uses --newer-than with ISO format
        cmd.extend(["--newer-than", cutoff.strftime("%Y-%m-%d")])

    # Add long format for size/time info
    if long_format:
        cmd.append("--long")

    # Add the pattern
    cmd.append(pattern)

    success, stdout, stderr, _ = runner.run(
        cmd,
        repo_config=repo_config
    )

    if not success:
        if verbose:
            print(f"    Error searching {repo_name}: {stderr}")
        return []

    # Parse JSON output
    matches = []
    for line in stdout.strip().split('\n'):
        if not line.strip():
            continue

        try:
            result = json.loads(line)

            # restic find --json returns objects with 'matches' array
            if 'matches' in result:
                snapshot_info = result.get('snapshot', '')
                for match in result.get('matches', []):
                    matches.append({
                        'repo': repo_name,
                        'snapshot': snapshot_info,
                        'path': match.get('path', ''),
                        'size': match.get('size'),
                        'mtime': match.get('mtime'),
                        'type': match.get('type', 'file'),
                    })
            # Handle flat format (path per line)
            elif 'path' in result:
                matches.append({
                    'repo': repo_name,
                    'snapshot': result.get('snapshot', ''),
                    'path': result.get('path', ''),
                    'size': result.get('size'),
                    'mtime': result.get('mtime'),
                    'type': result.get('type', 'file'),
                })

        except json.JSONDecodeError:
            # Try treating as plain path (non-JSON line)
            if verbose:
                logging.debug(f"Non-JSON line: {line}")
            continue

    return matches


def restore_file(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    snapshot_id: str,
    file_path: str,
    target_dir: str
) -> bool:
    """Restore a specific file from a snapshot.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        snapshot_id: Snapshot ID containing the file
        file_path: Path of the file within the snapshot
        target_dir: Directory to restore to

    Returns:
        True if restore succeeded
    """
    # Ensure target directory exists
    os.makedirs(target_dir, exist_ok=True)

    # Build restore command with include filter
    cmd = [
        "restore",
        snapshot_id,
        "--target", target_dir,
        "--include", file_path
    ]

    print(f"Restoring {file_path} to {target_dir}...")

    success, stdout, stderr, _ = runner.run(
        cmd,
        repo_config=repo_config,
        capture_output=False  # Show progress
    )

    if success:
        print(f"Restored successfully to: {target_dir}")
        return True
    else:
        print(f"Restore failed: {stderr}")
        return False


def list_repositories(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """List all configured repositories."""
    print("\nAvailable Repositories:")
    for i, repo in enumerate(config.get('repositories', [])):
        repo_path = utils.get_repo_path(repo)
        print(f"  [{i}] {repo.get('name')} ({repo_path})")
    return config.get('repositories', [])


def main():
    parser = argparse.ArgumentParser(description="Find files in Restic backups")
    parser.add_argument("pattern", nargs='?',
                        help="File pattern to search for (glob syntax: *.py, report*, [a-z]*.txt)")
    parser.add_argument("--repo", type=str, default=None,
                        help="Comma-separated list of repo names to search (default: all)")
    parser.add_argument("--newer", type=str, default=None,
                        help="Only search snapshots newer than (e.g., 7d, 24h, 30m)")
    parser.add_argument("--long", "-l", action="store_true",
                        help="Show detailed file info (size, modification time)")
    parser.add_argument("--restore", type=str, default=None, nargs='?',
                        const=str(Path.home() / "Downloads"),
                        help="Restore found file(s) to directory (default: ~/Downloads)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Show detailed output")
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

    # Validate restic is available
    restic_ok, restic_result = utils.check_tool_available(utils.RESTIC_EXE)
    if not restic_ok:
        print(f"ERROR: {restic_result}", file=sys.stderr)
        print(utils.get_restic_install_instructions(), file=sys.stderr)
        sys.exit(EXIT_TOOL_ERROR)

    # Initialize runner
    try:
        runner = utils.ResticRunner()
        config = runner.config
    except SystemExit:
        sys.exit(EXIT_CONFIG_ERROR)

    repos = config.get('repositories', [])

    # Filter repos if specified
    if args.repo:
        repo_filter = [r.strip() for r in args.repo.split(',')]
        repos = [r for r in repos if r.get('name') in repo_filter]
        if not repos:
            print(f"No matching repositories found for: {args.repo}")
            sys.exit(EXIT_CONFIG_ERROR)

    # Check if pattern provided
    if not args.pattern:
        print("Usage: python restic-find-files.py <pattern> [options]")
        print("\nExamples:")
        print('  python restic-find-files.py "*.py"              # Find all Python files')
        print('  python restic-find-files.py "report*.pdf"       # Find PDFs starting with "report"')
        print('  python restic-find-files.py "*.doc" --newer 7d  # Files from last 7 days')
        list_repositories(config)
        sys.exit(EXIT_SUCCESS)

    # Parse newer-than duration
    newer_than = parse_duration(args.newer) if args.newer else None

    # Search for files
    print(f"\nSearching for: {args.pattern}")
    if args.newer:
        print(f"In snapshots newer than: {args.newer}")
    print("-" * 60)

    all_matches = []

    for repo in repos:
        matches = find_in_repo(
            runner, repo, args.pattern,
            newer_than=newer_than,
            long_format=args.long,
            verbose=args.verbose
        )

        if matches:
            all_matches.extend(matches)

            # Print matches as they're found
            for m in matches:
                if args.long and m.get('size') is not None:
                    size_str = utils.format_size(m.get('size', 0))
                    mtime = m.get('mtime', '')[:19] if m.get('mtime') else 'unknown'
                    print(f"  {m['repo']:15} {size_str:>10} {mtime:19} {m['path']}")
                else:
                    print(f"  {m['repo']:15} {m['path']}")

    print("-" * 60)

    if not all_matches:
        print("No matching files found.")
        sys.exit(EXIT_NO_RESULTS)

    print(f"Found {len(all_matches)} match(es)")

    # Restore if requested
    if args.restore:
        if len(all_matches) == 1:
            match = all_matches[0]
            # Find the repo config for this match
            repo_config = next((r for r in repos if r.get('name') == match['repo']), None)
            if repo_config:
                # Extract snapshot ID from match
                snapshot = match.get('snapshot', '')
                if isinstance(snapshot, dict):
                    snapshot_id = snapshot.get('short_id', snapshot.get('id', ''))
                else:
                    snapshot_id = str(snapshot)

                if snapshot_id:
                    restore_file(runner, repo_config, snapshot_id, match['path'], args.restore)
                else:
                    print("Could not determine snapshot ID for restore")
        else:
            print(f"\nMultiple matches found. To restore, specify a more specific pattern")
            print("or use restic restore directly:")
            print(f"  restic restore <snapshot_id> --target {args.restore} --include <path>")

    sys.exit(EXIT_SUCCESS)


if __name__ == "__main__":
    main()
