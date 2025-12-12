#!/usr/bin/env python
"""
restic-find-files.py - Search for files across Restic backup snapshots.

Uses restic's native 'find' command to search for files by pattern across
all snapshots in configured repositories. Results are grouped by file path
showing all versions across snapshots.

Features:
- Pattern matching using restic's find (glob patterns)
- Pass-through of restic find options (--snapshot, --newest, --oldest, etc.)
- Post-filtering by path pattern (--path-glob)
- Grouped output showing file versions across snapshots
- Interactive restore with organized directory structure
- Cross-platform support

Pattern Syntax (restic find):
    *        Matches any characters (zero or more)
    ?        Matches exactly one character
    [abc]    Matches one character from the set
    [a-z]    Matches one character in the range

Usage:
    python restic-find-files.py "*.py"                    # Find all .py files
    python restic-find-files.py "*.py" --path-glob "*helpers*"  # Filter by path
    python restic-find-files.py "*.doc" -N 2025-01-01     # Files modified since date
    python restic-find-files.py "config.yaml" --changes   # Only show changed versions
    python restic-find-files.py "*.txt" --restore         # Interactive restore

Requires:
    - restic-helpers.yaml with repository definitions
    - Password configured via yaml, environment variable, or .env file
    - restic CLI installed and in PATH
"""
import os
import sys
import stat
import logging
import argparse
import json
import fnmatch
import tempfile
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from collections import defaultdict

import restic_utils as utils

# Exit codes
EXIT_SUCCESS = 0
EXIT_TOOL_ERROR = 1
EXIT_CONFIG_ERROR = 2
EXIT_NO_RESULTS = 3


def parse_snapshot_time(time_str: str) -> float:
    """Parse snapshot time string to Unix timestamp."""
    if not time_str:
        return 0
    try:
        if time_str.endswith('Z'):
            return datetime.fromisoformat(time_str.replace('Z', '+00:00')).timestamp()
        return datetime.fromisoformat(time_str).timestamp()
    except (ValueError, TypeError):
        return 0


def format_time(time_str: str) -> str:
    """Format ISO timestamp for display."""
    if not time_str:
        return 'unknown'
    try:
        if time_str.endswith('Z'):
            dt = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
        else:
            dt = datetime.fromisoformat(time_str)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return time_str[:16] if len(time_str) >= 16 else time_str


def find_in_repo(
    runner: utils.ResticRunner,
    repo_config: Dict[str, Any],
    pattern: str,
    snapshots: Optional[List[str]] = None,
    newest: Optional[str] = None,
    oldest: Optional[str] = None,
    tags: Optional[List[str]] = None,
    ignore_case: bool = False
) -> List[Dict[str, Any]]:
    """Search for files in a repository using restic find.

    Args:
        runner: ResticRunner instance
        repo_config: Repository configuration dict
        pattern: Search pattern (glob)
        snapshots: List of snapshot IDs to search (pass-through to restic)
        newest: Newest modification date filter (pass-through to restic)
        oldest: Oldest modification date filter (pass-through to restic)
        tags: Tag filters (pass-through to restic)
        ignore_case: Case-insensitive search

    Returns:
        List of match dicts with 'repo', 'snapshot', 'snapshot_time', 'path', etc.
    """
    repo_name = repo_config.get('name', 'unknown')

    # Build find command with pass-through options
    cmd = ["find", "--json", "--long"]

    if snapshots:
        for snap_id in snapshots:
            cmd.extend(["--snapshot", snap_id])

    if newest:
        cmd.extend(["--newest", newest])

    if oldest:
        cmd.extend(["--oldest", oldest])

    if tags:
        for tag in tags:
            cmd.extend(["--tag", tag])

    if ignore_case:
        cmd.append("--ignore-case")

    # Add the pattern
    cmd.append(pattern)

    success, stdout, stderr, _ = runner.run(
        cmd,
        repo_config=repo_config
    )

    if not success:
        logging.warning(f"Error searching {repo_name}: {stderr}")
        return []

    # Parse JSON output - restic find --json returns a JSON array
    matches = []
    output = stdout.strip()
    if not output:
        return matches

    try:
        results = json.loads(output)
        if not isinstance(results, list):
            results = [results]

        for result in results:
            if 'matches' in result:
                snapshot_id = result.get('snapshot', '')
                # Get snapshot time from the hits field or use empty
                snapshot_time = result.get('time', '')
                for match in result.get('matches', []):
                    matches.append({
                        'repo': repo_name,
                        'snapshot': snapshot_id,
                        'snapshot_time': snapshot_time,
                        'path': match.get('path', ''),
                        'size': match.get('size'),
                        'mtime': match.get('mtime'),
                        'type': match.get('type', 'file'),
                    })
    except json.JSONDecodeError as e:
        logging.debug(f"JSON parse error: {e}")

    return matches


def get_snapshot_times(runner: utils.ResticRunner, repo_config: Dict[str, Any]) -> Dict[str, str]:
    """Get mapping of snapshot IDs to their times."""
    success, stdout, _, _ = runner.run(["snapshots", "--json"], repo_config=repo_config)
    if not success:
        return {}

    try:
        snapshots = json.loads(stdout)
        return {
            snap.get('id', '')[:8]: snap.get('time', '')
            for snap in snapshots
        }
    except (json.JSONDecodeError, TypeError):
        return {}


def group_matches(matches: List[Dict[str, Any]], snapshot_times: Dict[str, str]) -> Dict[str, List[Dict[str, Any]]]:
    """Group matches by (repo, path) and sort versions by time.

    Returns dict keyed by (repo, path) tuple, values are lists of versions sorted newest first.
    """
    grouped = defaultdict(list)

    for match in matches:
        key = (match['repo'], match['path'])
        # Add snapshot time if not present
        if not match.get('snapshot_time') and match.get('snapshot'):
            snap_id = match['snapshot'][:8] if len(match['snapshot']) >= 8 else match['snapshot']
            match['snapshot_time'] = snapshot_times.get(snap_id, '')
        grouped[key].append(match)

    # Sort each group by snapshot time (newest first)
    for key in grouped:
        grouped[key].sort(key=lambda m: parse_snapshot_time(m.get('snapshot_time', '')), reverse=True)

    return grouped


def filter_by_path_glob(grouped: Dict[str, List[Dict[str, Any]]], path_glob: str) -> Dict[str, List[Dict[str, Any]]]:
    """Filter grouped results by path glob pattern."""
    filtered = {}
    for (repo, path), versions in grouped.items():
        if fnmatch.fnmatch(path, path_glob) or fnmatch.fnmatch(path.lower(), path_glob.lower()):
            filtered[(repo, path)] = versions
    return filtered


def detect_changes(versions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mark versions as 'added', 'modified', or 'unchanged'.

    Compares consecutive versions by size and mtime.
    Returns versions with 'change_type' added.
    """
    if not versions:
        return versions

    result = []
    prev_size = None
    prev_mtime = None

    # Process in reverse (oldest first) to detect changes correctly
    for v in reversed(versions):
        v = v.copy()
        curr_size = v.get('size')
        curr_mtime = v.get('mtime')

        if prev_size is None:
            v['change_type'] = 'added'
        elif curr_size != prev_size or curr_mtime != prev_mtime:
            v['change_type'] = 'modified'
        else:
            v['change_type'] = 'unchanged'

        prev_size = curr_size
        prev_mtime = curr_mtime
        result.append(v)

    # Reverse back to newest-first order
    result.reverse()
    return result


def print_results(
    grouped: Dict[str, List[Dict[str, Any]]],
    changes_only: bool = False
) -> Tuple[int, int]:
    """Print results grouped by snapshot (newest first).

    Returns tuple of (unique_files, unique_snapshots).
    """
    # Reorganize data: group by (repo, snapshot) -> list of files
    by_snapshot: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    snapshot_times: Dict[str, str] = {}

    for (repo, path), versions in grouped.items():
        for v in versions:
            snap_id = v.get('snapshot', '')[:8]
            key = (repo, snap_id)
            by_snapshot[key].append({
                'path': path,
                'size': v.get('size'),
                'type': v.get('type', 'file'),
                'mtime': v.get('mtime', ''),
            })
            if snap_id and v.get('snapshot_time'):
                snapshot_times[snap_id] = v.get('snapshot_time', '')

    # Sort snapshots by time (newest first for display)
    def snap_sort_key(item):
        (repo, snap_id), files = item
        snap_time = snapshot_times.get(snap_id, '')
        return (-parse_snapshot_time(snap_time), repo, snap_id)

    sorted_snapshots = sorted(by_snapshot.items(), key=snap_sort_key)

    # Build change info by processing oldest-to-newest
    # to determine which files changed FROM the previous (older) snapshot
    # Key: (repo, snap_id) -> dict of {path: change_type}
    # change_type: '+' = added, 'M' = modified, ' ' = unchanged
    change_info: Dict[Tuple[str, str], Dict[str, str]] = {}
    prev_state: Dict[str, Tuple[Any, str]] = {}  # path -> (size, mtime)

    # Iterate oldest to newest (reverse of sorted_snapshots)
    for (repo, snap_id), files in reversed(sorted_snapshots):
        current_state: Dict[str, Tuple[Any, str]] = {}
        changes: Dict[str, str] = {}

        for f in files:
            path = f['path']
            current_state[path] = (f.get('size'), f.get('mtime', ''))

            prev = prev_state.get(path)
            if prev is None:
                # New file (not in previous/older snapshot)
                changes[path] = '+'
            elif prev != current_state[path]:
                # File changed from older snapshot
                changes[path] = 'M'
            else:
                # Unchanged
                changes[path] = ' '

        change_info[(repo, snap_id)] = changes
        prev_state = current_state

    # Print by snapshot (newest first)
    total_files = set()
    total_snapshots = set()
    current_repo = None
    is_first = True

    for (repo, snap_id), files in sorted_snapshots:
        if not files:
            continue

        # Filter to changed files if --changes mode
        snap_changes = change_info.get((repo, snap_id), {})
        if changes_only:
            # Only show new (+) or modified (M) files
            display_files = [f for f in files if snap_changes.get(f['path'], ' ') != ' ']
        else:
            display_files = files

        # Skip snapshot if no changes to show
        if not display_files:
            continue

        total_snapshots.add(snap_id)
        for f in display_files:
            total_files.add((repo, f['path']))

        # Print repo header if changed
        if repo != current_repo:
            if current_repo is not None:
                print()
            print(f"[{repo}]")
            current_repo = repo

        # Print snapshot header
        snap_time = format_time(snapshot_times.get(snap_id, ''))
        status = ' (latest)' if is_first else ''
        print(f"  snapshot {snap_id}  {snap_time}{status}")
        is_first = False

        # Sort files by path and print
        for f in sorted(display_files, key=lambda x: x['path']):
            mtime = format_time(f.get('mtime', ''))
            if f.get('type') == 'dir':
                size = '<dir>'
            elif f.get('size') is not None:
                size = utils.format_size(f.get('size', 0))
            else:
                size = '?'
            # Show change indicator: + = added, M = modified, space = unchanged
            indicator = snap_changes.get(f['path'], ' ')
            print(f"    {indicator} {mtime}  {f['path']}  {size}")

    return len(total_files), len(total_snapshots)


def interactive_restore(
    runner: utils.ResticRunner,
    repos: List[Dict[str, Any]],
    grouped: Dict[str, List[Dict[str, Any]]],
    target_dir: str
) -> bool:
    """Interactive restore with menu-driven selection.

    Args:
        runner: ResticRunner instance
        repos: List of repository configs
        grouped: Grouped match results
        target_dir: Base directory for restore

    Returns:
        True if any restore succeeded
    """
    # Build all items with metadata
    all_items = []
    snapshots_set = set()
    for (repo, path), versions in sorted(grouped.items()):
        for v in versions:
            snap_id = v.get('snapshot', '')[:8]
            snapshots_set.add(snap_id)
            all_items.append({
                'repo': repo,
                'path': path,
                'filename': Path(path).name,
                'snapshot': v.get('snapshot', ''),
                'snap_id': snap_id,
                'snapshot_time': v.get('snapshot_time', ''),
                'size': v.get('size', 0) or 0,
                'mtime': v.get('mtime', ''),
            })

    if not all_items:
        print("No files to restore.")
        return False

    # Build change info (same logic as print_results)
    # Group by snapshot first
    by_snapshot: Dict[str, List[Dict]] = defaultdict(list)
    for item in all_items:
        by_snapshot[item['snap_id']].append(item)

    # Sort snapshots by time (oldest first for change detection)
    snapshot_times = {}
    for item in all_items:
        if item['snap_id'] and item['snapshot_time']:
            snapshot_times[item['snap_id']] = item['snapshot_time']

    sorted_snap_ids = sorted(
        by_snapshot.keys(),
        key=lambda s: parse_snapshot_time(snapshot_times.get(s, ''))
    )

    # Compute change flags
    change_flags: Dict[Tuple[str, str], str] = {}  # (snap_id, path) -> '+'/M'/' '
    prev_state: Dict[str, Tuple[Any, str]] = {}

    for snap_id in sorted_snap_ids:
        current_state: Dict[str, Tuple[Any, str]] = {}
        for item in by_snapshot[snap_id]:
            path = item['path']
            current_state[path] = (item['size'], item['mtime'])
            prev = prev_state.get(path)
            if prev is None:
                change_flags[(snap_id, path)] = '+'
            elif prev != current_state[path]:
                change_flags[(snap_id, path)] = 'M'
            else:
                change_flags[(snap_id, path)] = ' '
        prev_state = current_state

    # Add change flag to each item
    for item in all_items:
        item['change'] = change_flags.get((item['snap_id'], item['path']), ' ')

    # Selection state
    selected = set(range(len(all_items)))  # Start with all selected
    # Use dict for mutable state that can be modified in nested functions
    trim_opts = {'strip_prefix': False, 'common_prefix': ''}

    def get_common_prefix():
        """Get the longest common directory prefix of selected paths."""
        sel_items = [all_items[i] for i in selected]
        if not sel_items:
            return ""
        # Normalize to forward slashes (restic uses POSIX-style paths)
        paths = [item['path'].replace('\\', '/') for item in sel_items]
        if len(paths) == 1:
            # Single file - use its directory
            parent = str(Path(paths[0]).parent).replace('\\', '/')
            return parent + "/" if not parent.endswith('/') else parent
        # Find common prefix using forward-slash normalized paths
        try:
            prefix = os.path.commonpath(paths).replace('\\', '/')
        except ValueError:
            # No common path (e.g., different drives on Windows)
            return ""
        # commonpath already returns the longest common directory path
        # Just add trailing slash
        if prefix and not prefix.endswith('/'):
            prefix += '/'
        return prefix

    def get_summary():
        """Get summary of current selection."""
        sel_items = [all_items[i] for i in selected]
        snaps = set(item['snap_id'] for item in sel_items)
        files = set(item['path'] for item in sel_items)
        total_size = sum(item['size'] for item in sel_items)
        return len(snaps), len(files), len(sel_items), total_size

    def print_summary():
        """Print current selection summary."""
        n_snaps, n_files, n_items, total_size = get_summary()
        size_str = utils.format_size(total_size)
        print(f"  Selected: {n_snaps} snapshot(s), {n_files} unique file(s), {n_items} version(s) ({size_str})")

    def list_snapshots():
        """List available snapshots."""
        snap_info = {}
        for item in all_items:
            sid = item['snap_id']
            if sid not in snap_info:
                snap_info[sid] = {'time': item['snapshot_time'], 'count': 0}
            snap_info[sid]['count'] += 1
        print("\n  Available snapshots:")
        for i, sid in enumerate(sorted(snap_info.keys(),
                                       key=lambda s: parse_snapshot_time(snap_info[s]['time']),
                                       reverse=True), 1):
            info = snap_info[sid]
            t = format_time(info['time'])
            print(f"    [{i}] {sid}  {t}  ({info['count']} files)")
        return list(sorted(snap_info.keys(),
                          key=lambda s: parse_snapshot_time(snap_info[s]['time']),
                          reverse=True))

    def print_items(indices, title):
        """Print a list of items."""
        items = [all_items[i] for i in sorted(indices)]
        if not items:
            print(f"\n  {title}: (none)")
            return
        print(f"\n  {title} ({len(items)} items):")
        print("  " + "-" * 58)
        for item in sorted(items, key=lambda x: (x['snap_id'], x['path'])):
            snap_time = format_time(item['snapshot_time'])
            size = utils.format_size(item['size']) if item['size'] else '?'
            print(f"    {item['change']} {item['snap_id']}  {snap_time}  {size:>10}  {item['filename']}")
            print(f"      {item['path']}")
        print("  " + "-" * 58)

    # Menu loop
    print(f"\n{'=' * 60}")
    print(f"Restore to: {target_dir}")
    print(f"Total: {len(all_items)} file version(s) across {len(snapshots_set)} snapshot(s)")
    print_summary()

    while True:
        trim_display = trim_opts['common_prefix'].rstrip('/') if trim_opts['strip_prefix'] else ""
        trim_status = f" (trim: {trim_display})" if trim_display else ""
        print(f"\n[a]ll  [c]hanges  [n]ewest  [s]napshot  [f]ile  [p]ath  [t]rim  [l]ist  [e]xcluded  [r]eset  [g]o  [q]uit{trim_status}")
        choice = input("Action: ").strip().lower()

        if choice == 'q' or choice == '':
            print("Cancelled.")
            return False

        elif choice == 'a':
            # Select all
            selected = set(range(len(all_items)))
            print("  -> Selected ALL files")
            print_summary()

        elif choice == 'c':
            # Only changed files (+ or M)
            selected = set(i for i, item in enumerate(all_items) if item['change'] != ' ')
            print("  -> Selected only CHANGED files (+/M)")
            print_summary()

        elif choice == 'n':
            # Newest/latest version of each file
            seen = set()
            selected = set()
            # Sort by time descending, then pick first of each path
            sorted_items = sorted(enumerate(all_items),
                                  key=lambda x: parse_snapshot_time(x[1]['snapshot_time']),
                                  reverse=True)
            for i, item in sorted_items:
                if item['path'] not in seen:
                    selected.add(i)
                    seen.add(item['path'])
            print("  -> Selected NEWEST version of each file")
            print_summary()

        elif choice == 'l':
            # List selected items
            print_items(selected, "Selected files")

        elif choice == 'e':
            # List excluded items
            excluded = set(range(len(all_items))) - selected
            print_items(excluded, "Excluded files")

        elif choice == 's':
            # Select by snapshot
            snap_list = list_snapshots()
            snap_choice = input("  Snapshot number(s) or ID prefix (comma-separated): ").strip()
            if snap_choice:
                target_snaps = set()
                for part in snap_choice.replace(',', ' ').split():
                    part = part.strip()
                    if part.isdigit():
                        idx = int(part) - 1
                        if 0 <= idx < len(snap_list):
                            target_snaps.add(snap_list[idx])
                    else:
                        # Match by prefix
                        for sid in snap_list:
                            if sid.startswith(part):
                                target_snaps.add(sid)
                if target_snaps:
                    selected = set(i for i, item in enumerate(all_items)
                                   if item['snap_id'] in target_snaps)
                    print(f"  -> Selected snapshots: {', '.join(sorted(target_snaps))}")
                    print_summary()
                else:
                    print("  No matching snapshots")

        elif choice == 'f':
            # Filter by filename glob
            pattern = input("  Filename pattern (glob, e.g. *.py): ").strip()
            if pattern:
                selected = set(i for i, item in enumerate(all_items)
                               if fnmatch.fnmatch(item['filename'], pattern) or
                                  fnmatch.fnmatch(item['filename'].lower(), pattern.lower()))
                print(f"  -> Selected files matching: {pattern}")
                print_summary()

        elif choice == 'p':
            # Filter by path glob
            pattern = input("  Path pattern (glob, e.g. *src*): ").strip()
            if pattern:
                selected = set(i for i, item in enumerate(all_items)
                               if fnmatch.fnmatch(item['path'], pattern) or
                                  fnmatch.fnmatch(item['path'].lower(), pattern.lower()))
                print(f"  -> Selected paths matching: {pattern}")
                print_summary()

        elif choice == 't':
            # Toggle trim common prefix
            if trim_opts['strip_prefix']:
                trim_opts['strip_prefix'] = False
                trim_opts['common_prefix'] = ""
                print("  -> Trim prefix: OFF (full paths will be restored)")
            else:
                trim_opts['common_prefix'] = get_common_prefix()
                if trim_opts['common_prefix']:
                    trim_opts['strip_prefix'] = True
                    print(f"  -> Trim prefix: ON")
                    # Show without trailing slash for cleaner display
                    display_prefix = trim_opts['common_prefix'].rstrip('/')
                    print(f"     Will strip prefix: {display_prefix}")
                    # Show example
                    example_item = all_items[next(iter(selected))]
                    example_path = example_item['path']
                    if example_path.startswith(trim_opts['common_prefix']):
                        trimmed = example_path[len(trim_opts['common_prefix']):]
                        print(f"     Example: {example_path}")
                        print(f"          ->  {trimmed}")
                else:
                    print("  -> No common prefix found")

        elif choice == 'r':
            # Reset to all
            selected = set(range(len(all_items)))
            print("  -> Reset to ALL")
            print_summary()

        elif choice == 'g':
            # Go - perform restore
            if not selected:
                print("  Nothing selected!")
                continue

            n_snaps, n_files, n_items, total_size = get_summary()

            # Show what paths will be created
            to_restore = [all_items[i] for i in selected]
            restore_paths = set()
            for item in to_restore:
                snap_time = format_time(item['snapshot_time']).replace(':', '-').replace(' ', '_')
                restore_path = os.path.join(
                    target_dir,
                    f"{item['repo']}-restored",
                    f"{snap_time}_{item['snap_id']}"
                )
                restore_paths.add(restore_path)

            # Find common base directory for restore paths
            restore_base_dirs = set(os.path.dirname(rp) for rp in restore_paths)
            print(f"\nAbout to restore {n_items} file(s) ({utils.format_size(total_size)}) from {len(restore_paths)} snapshot(s) to:")
            for base_dir in sorted(restore_base_dirs):
                print(f"  {base_dir}")
            if trim_opts['strip_prefix'] and trim_opts['common_prefix']:
                print(f"  (stripping prefix: {trim_opts['common_prefix'].rstrip('/')})")
            confirm = input("Proceed? [y/N]: ").strip().lower()
            if confirm != 'y':
                print("  Restore cancelled")
                continue

            # Group items by (repo, snapshot) for efficient restore
            by_repo_snap: Dict[Tuple[str, str], List[Dict]] = defaultdict(list)
            for item in to_restore:
                key = (item['repo'], item['snap_id'])
                by_repo_snap[key].append(item)

            print(f"\nRestoring {len(to_restore)} file(s) in {len(by_repo_snap)} batch(es)...")
            total_restored = 0
            total_failed = 0

            for (repo_name, snap_id), items in by_repo_snap.items():
                repo_config = next((r for r in repos if r.get('name') == repo_name), None)
                if not repo_config:
                    print(f"  Skipping {len(items)} file(s) from {repo_name}: repo not found")
                    total_failed += len(items)
                    continue

                # Get full snapshot ID and time from first item
                full_snap_id = items[0]['snapshot']
                snap_time = format_time(items[0]['snapshot_time']).replace(':', '-').replace(' ', '_')

                # Create restore directory structure: target/repo-restored/YYYY-MM-DD_HH-MM_snapid/
                restore_subdir = os.path.join(
                    target_dir,
                    f"{repo_name}-restored",
                    f"{snap_time}_{snap_id}"
                )
                os.makedirs(restore_subdir, exist_ok=True)

                print(f"  {snap_id}: {len(items)} file(s)")
                for item in items:
                    print(f"    {item['change']} {item['filename']}")

                # Use --include-file for efficiency (avoids command-line length limits)
                with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as f:
                    include_file = f.name
                    for item in items:
                        f.write(item['path'] + '\n')

                try:
                    cmd = ["restore", full_snap_id, "--target", restore_subdir,
                           "--include-file", include_file]
                    success, _, stderr, _ = runner.run(cmd, repo_config=repo_config)

                    if success:
                        total_restored += len(items)
                        # Strip common prefix if enabled
                        if trim_opts['strip_prefix'] and trim_opts['common_prefix']:
                            # Normalize prefix for path comparison
                            norm_prefix = trim_opts['common_prefix'].replace('\\', '/').rstrip('/')
                            prefix_dir = os.path.join(restore_subdir, norm_prefix.lstrip('/'))
                            if os.path.isdir(prefix_dir):
                                # Move all contents up to restore_subdir
                                for item_name in os.listdir(prefix_dir):
                                    src = os.path.join(prefix_dir, item_name)
                                    dst = os.path.join(restore_subdir, item_name)
                                    if os.path.exists(dst):
                                        # Handle collision - add suffix
                                        base, ext = os.path.splitext(item_name)
                                        dst = os.path.join(restore_subdir, f"{base}_from_prefix{ext}")
                                    shutil.move(src, dst)
                                # Remove the now-empty prefix directory tree
                                # Find the root of the prefix structure (first path component)
                                first_component = norm_prefix.lstrip('/').split('/')[0]
                                if first_component:
                                    prefix_root = os.path.join(restore_subdir, first_component)
                                    norm_root = os.path.normpath(prefix_root)
                                    norm_subdir = os.path.normpath(restore_subdir)

                                    # Safety checks - must pass ALL to delete
                                    is_safe = True
                                    is_safe = is_safe and first_component != ''
                                    is_safe = is_safe and len(norm_root) > len(norm_subdir)
                                    is_safe = is_safe and norm_root.startswith(norm_subdir + os.sep)
                                    is_safe = is_safe and norm_root not in ('C:\\', 'C:/', '/', '')
                                    is_safe = is_safe and os.path.isdir(norm_root)
                                    # Double-check with relpath (handles edge cases)
                                    try:
                                        rel = os.path.relpath(norm_root, norm_subdir)
                                        is_safe = is_safe and not rel.startswith('..')
                                        is_safe = is_safe and rel != '.'
                                    except ValueError:
                                        is_safe = False  # Different drives on Windows

                                    if is_safe:
                                        def handle_readonly(func, path, _exc_info):
                                            """Handle read-only files during rmtree."""
                                            os.chmod(path, stat.S_IWRITE)
                                            func(path)
                                        try:
                                            shutil.rmtree(norm_root, onerror=handle_readonly)
                                        except OSError:
                                            pass  # Ignore errors cleaning up
                    else:
                        print(f"    Failed: {stderr}")
                        total_failed += len(items)
                finally:
                    # Clean up temp file
                    try:
                        os.unlink(include_file)
                    except OSError:
                        pass

            print(f"\nRestored {total_restored}/{len(to_restore)} file(s) to:")
            for base_dir in sorted(restore_base_dirs):
                print(f"  {base_dir}")
            if trim_opts['strip_prefix'] and trim_opts['common_prefix']:
                print(f"  (stripped prefix: {trim_opts['common_prefix'].rstrip('/')})")
            if total_failed:
                print(f"  ({total_failed} failed)")
            return total_restored > 0

        else:
            print(f"  Unknown option: {choice}")


def list_repositories(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """List all configured repositories."""
    print("\nAvailable Repositories:")
    for i, repo in enumerate(config.get('repositories', [])):
        repo_path = utils.get_repo_path(repo)
        print(f"  [{i}] {repo.get('name')} ({repo_path})")
    return config.get('repositories', [])


def main():
    parser = argparse.ArgumentParser(
        description="Find files in Restic backups",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s "*.py"                         Find all Python files
  %(prog)s "*.py" --path-glob "*helpers*" Filter to paths containing 'helpers'
  %(prog)s "config.yaml" -N 2025-01-01    Files modified since Jan 1, 2025
  %(prog)s "*.txt" --changes              Only show new/changed versions
  %(prog)s "report.pdf" --restore         Interactive restore
"""
    )
    parser.add_argument("pattern", nargs='?',
                        help="File pattern to search for (glob syntax: *.py, report*, [a-z]*.txt)")
    parser.add_argument("--repo", type=str, default=None,
                        help="Comma-separated list of repo names to search (default: all)")

    # Pass-through restic options
    parser.add_argument("-s", "--snapshot", action="append", dest="snapshots", metavar="ID",
                        help="Search specific snapshot(s) (can repeat)")
    parser.add_argument("-N", "--newest", type=str, metavar="DATE",
                        help="Newest modification date/time")
    parser.add_argument("-O", "--oldest", type=str, metavar="DATE",
                        help="Oldest modification date/time")
    parser.add_argument("--tag", action="append", dest="tags", metavar="TAG",
                        help="Filter by snapshot tags (can repeat)")
    parser.add_argument("-i", "--ignore-case", action="store_true",
                        help="Case-insensitive pattern match")

    # New options
    parser.add_argument("--path-glob", type=str, metavar="PATTERN",
                        help="Filter results by path glob (e.g., '*helpers*')")
    parser.add_argument("--changes", action="store_true",
                        help="Only show files that are new or changed between snapshots")

    # Output and restore options
    parser.add_argument("--restore", type=str, default=None, nargs='?',
                        const=str(Path.home() / "Downloads"),
                        help="Restore found file(s) to directory (default: ~/Downloads)")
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
        print('  python restic-find-files.py "*.py"                    # Find all Python files')
        print('  python restic-find-files.py "*.py" --path-glob "*src*" # Filter by path')
        print('  python restic-find-files.py "*.doc" -N 2025-01-01     # Files since date')
        print('  python restic-find-files.py "config.yaml" --changes   # Only changed versions')
        list_repositories(config)
        sys.exit(EXIT_SUCCESS)

    # Build search description
    search_desc = f"Searching for: {args.pattern}"
    if args.path_glob:
        search_desc += f" (path: {args.path_glob})"
    print(f"\n{search_desc}")
    print("-" * 60)

    # Search in all repos and collect matches
    all_matches = []
    all_snapshot_times = {}

    for repo in repos:
        # Get snapshot times for this repo
        snap_times = get_snapshot_times(runner, repo)
        all_snapshot_times.update(snap_times)

        matches = find_in_repo(
            runner, repo, args.pattern,
            snapshots=args.snapshots,
            newest=args.newest,
            oldest=args.oldest,
            tags=args.tags,
            ignore_case=args.ignore_case
        )
        all_matches.extend(matches)

    if not all_matches:
        print("No matching files found.")
        sys.exit(EXIT_NO_RESULTS)

    # Group matches by (repo, path)
    grouped = group_matches(all_matches, all_snapshot_times)

    # Apply path-glob filter if specified
    if args.path_glob:
        grouped = filter_by_path_glob(grouped, args.path_glob)
        if not grouped:
            print(f"No files matching path pattern: {args.path_glob}")
            sys.exit(EXIT_NO_RESULTS)

    # Print results
    total_files, total_snapshots = print_results(grouped, changes_only=args.changes)

    print("-" * 60)
    print(f"Found {total_files} unique file(s) across {total_snapshots} snapshot(s)")

    # Restore if requested
    if args.restore is not None:
        interactive_restore(runner, repos, grouped, args.restore)

    sys.exit(EXIT_SUCCESS)


if __name__ == "__main__":
    main()
