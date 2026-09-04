"""
restic_utils.py - Shared utilities for Restic backup scripts.

Provides common functionality used across all Restic scripts:
- Configuration loading from YAML (with path normalization)
- ResticRunner class for command execution and password management
- RcloneSyncRunner class for repository sync operations
- Timestamp formatting (local or UTC)
- pythonw.exe detection for background task scheduling
- Windows Task Scheduler registration
- Cross-platform support (Windows and Unix)

Config field names:
    - repo - restic repository path (local or rclone:remote:path)
    - password / password_env / password_file / password_command
    - sources - list of paths to back up
    - exclude - list of exclude patterns
    - exclude_file - list of files containing exclude patterns
    - retention - dict of keep-* options for forget
    - use-vss - enable Windows VSS snapshots
    - sync-to - list of sync destinations (type, interval, extra-args)
    - sync-from - sync from cloud before backup (remote-path, local-path)
    - backup-interval - minimum time between backups (e.g., '15m', '1h')
    - prune-interval - time between auto-prune runs (e.g., '4w', default)
    - wsl - run restic via WSL for this repo (boolean)
    - tags - list of tags to apply to snapshots
    - one-file-system - don't cross filesystem boundaries
    - exclude_if_present - exclude dirs containing these files

Password lookup order:
    1. yaml config: password field
    2. yaml config: password_env field (name of env var)
    3. ENV: RESTIC_PASSWORD_{REPO_NAME}
    4. .env.local: RESTIC_PASSWORD_{REPO_NAME}
    5. .env: RESTIC_PASSWORD_{REPO_NAME}
    6. ENV: RESTIC_PASSWORD (global fallback)
    7. .env.local: RESTIC_PASSWORD
    8. .env: RESTIC_PASSWORD
    9. yaml config: password_file field
    10. yaml config: password_command field
"""
import os
import sys
import subprocess
import platform
import logging
import yaml
import re
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Tuple, Optional, List, Dict, Any, Union

# Determine script directory for relative paths
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

RESTIC_EXE = "restic"
RCLONE_EXE = "rclone"
CONFIG_FILE = os.path.join(SCRIPT_DIR, "restic-helpers.yaml")
STATUS_FILE = os.path.join(Path.home(), ".restic-helpers-status.json")
TOOL_CACHE_TTL_HOURS = 24  # How long to cache tool availability checks


def check_tool_available(tool_name: str) -> Tuple[bool, str]:
    """Check if an external tool is available in PATH.

    Args:
        tool_name: Name of the executable to check (e.g., 'restic', 'rclone')

    Returns:
        Tuple of (is_available, version_or_error_message)
    """
    try:
        # Use 'where' on Windows, 'which' on Unix
        if sys.platform == "win32":
            result = subprocess.run(
                ["where", tool_name],
                capture_output=True,
                text=True,
                creationflags=0x08000000  # CREATE_NO_WINDOW
            )
        else:
            result = subprocess.run(
                ["which", tool_name],
                capture_output=True,
                text=True
            )

        if result.returncode != 0:
            return False, f"'{tool_name}' not found in PATH"

        # Try to get version
        try:
            version_result = subprocess.run(
                [tool_name, "version"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=0x08000000 if sys.platform == "win32" else 0
            )
            version = version_result.stdout.strip().split('\n')[0] if version_result.stdout else "unknown version"
            return True, version
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
            return True, "version unknown"

    except FileNotFoundError:
        return False, f"'{tool_name}' not found in PATH"
    except (subprocess.SubprocessError, OSError) as e:
        return False, str(e)


def get_cached_tool_info(tool_name: str) -> Optional[Dict[str, Any]]:
    """Get cached tool availability info from status file.

    Args:
        tool_name: Name of the tool (e.g., 'restic', 'rclone')

    Returns:
        Dict with 'available', 'version', 'last_checked' or None if not cached/expired.
    """
    status = _load_status_file()
    tools_cache = status.get('tools', {})
    tool_info = tools_cache.get(tool_name)

    if not tool_info:
        return None

    # Check if cache is still valid
    last_checked_str = tool_info.get('last_checked')
    if not last_checked_str:
        return None

    try:
        last_checked = datetime.fromisoformat(last_checked_str.replace('Z', '+00:00'))
        age_hours = (datetime.now(timezone.utc) - last_checked).total_seconds() / 3600
        if age_hours > TOOL_CACHE_TTL_HOURS:
            return None  # Cache expired
        return tool_info
    except (ValueError, TypeError):
        return None


def update_tool_cache(tool_name: str, available: bool, version: str) -> None:
    """Update cached tool availability info in status file.

    Args:
        tool_name: Name of the tool (e.g., 'restic', 'rclone')
        available: Whether the tool is available
        version: Version string or error message
    """
    status = _load_status_file()
    if 'tools' not in status:
        status['tools'] = {}

    status['tools'][tool_name] = {
        'available': available,
        'version': version,
        'last_checked': datetime.now(timezone.utc).isoformat()
    }
    _save_status_file(status)


def invalidate_tool_cache(tool_name: str) -> None:
    """Invalidate cached tool info (call when tool fails unexpectedly).

    Args:
        tool_name: Name of the tool to invalidate
    """
    status = _load_status_file()
    if 'tools' in status and tool_name in status['tools']:
        del status['tools'][tool_name]
        _save_status_file(status)


def get_restic_install_instructions() -> str:
    """Get installation instructions for Restic."""
    if sys.platform == "win32":
        return """
Restic is not installed or not in PATH.

Installation options:
  1. Winget (recommended):
     winget install restic.restic

  2. Scoop:
     scoop install restic

  3. Chocolatey:
     choco install restic

  4. Manual download:
     https://github.com/restic/restic/releases
     Download restic_X.X.X_windows_amd64.zip, extract, add to PATH

After installation, verify with: restic version
"""
    elif sys.platform == "darwin":
        return """
Restic is not installed or not in PATH.

Installation options:
  1. Homebrew (recommended):
     brew install restic

  2. MacPorts:
     sudo port install restic

  3. Manual download:
     https://github.com/restic/restic/releases

After installation, verify with: restic version
"""
    else:
        return """
Restic is not installed or not in PATH.

Installation options:
  1. Package manager (Debian/Ubuntu):
     sudo apt install restic

  2. Package manager (Fedora):
     sudo dnf install restic

  3. Package manager (Arch):
     sudo pacman -S restic

  4. Manual download:
     https://github.com/restic/restic/releases

After installation, verify with: restic version
"""


def get_rclone_install_instructions() -> str:
    """Get installation instructions for rclone."""
    if sys.platform == "win32":
        return """
rclone is not installed or not in PATH.

Installation options:
  1. Winget (recommended):
     winget install Rclone.Rclone

  2. Scoop:
     scoop install rclone

  3. Manual download:
     https://rclone.org/downloads/
     Download rclone-vX.X.X-windows-amd64.zip, extract, add to PATH

After installation:
  1. Verify with: rclone --version
  2. Configure remotes with: rclone config
"""
    elif sys.platform == "darwin":
        return """
rclone is not installed or not in PATH.

Installation options:
  1. Homebrew (recommended):
     brew install rclone

  2. Manual download:
     https://rclone.org/downloads/

After installation:
  1. Verify with: rclone --version
  2. Configure remotes with: rclone config
"""
    else:
        return """
rclone is not installed or not in PATH.

Installation options:
  1. Package manager:
     sudo apt install rclone  # Debian/Ubuntu
     sudo dnf install rclone  # Fedora

  2. Official installer (recommended for latest version):
     curl https://rclone.org/install.sh | sudo bash

  3. Manual download:
     https://rclone.org/downloads/

After installation:
  1. Verify with: rclone --version
  2. Configure remotes with: rclone config
"""


def validate_required_tools(require_rclone: bool = False) -> Tuple[bool, List[str]]:
    """Validate that required external tools are available.

    Uses cached tool availability from status file when available (24h TTL).
    Falls back to actual tool check if cache is missing or expired.

    Args:
        require_rclone: If True, also check for rclone availability

    Returns:
        Tuple of (all_tools_available, list_of_error_messages)
    """
    errors = []

    # Check restic (use cache if available)
    cached_restic = get_cached_tool_info(RESTIC_EXE)
    if cached_restic:
        restic_ok = cached_restic.get('available', False)
        restic_result = cached_restic.get('version', 'unknown')
        if restic_ok:
            logging.debug(f"Found restic (cached): {restic_result}")
    else:
        restic_ok, restic_result = check_tool_available(RESTIC_EXE)
        update_tool_cache(RESTIC_EXE, restic_ok, restic_result)
        if restic_ok:
            logging.debug(f"Found restic: {restic_result}")

    if not restic_ok:
        errors.append(f"ERROR: {restic_result}")
        errors.append(get_restic_install_instructions())

    # Check rclone if required (use cache if available)
    if require_rclone:
        cached_rclone = get_cached_tool_info(RCLONE_EXE)
        if cached_rclone:
            rclone_ok = cached_rclone.get('available', False)
            rclone_result = cached_rclone.get('version', 'unknown')
            if rclone_ok:
                logging.debug(f"Found rclone (cached): {rclone_result}")
        else:
            rclone_ok, rclone_result = check_tool_available(RCLONE_EXE)
            update_tool_cache(RCLONE_EXE, rclone_ok, rclone_result)
            if rclone_ok:
                logging.debug(f"Found rclone: {rclone_result}")

        if not rclone_ok:
            errors.append(f"ERROR: {rclone_result}")
            errors.append(get_rclone_install_instructions())

    return len(errors) == 0, errors


def is_rclone_repo(repo_path: str) -> bool:
    """Check if repo path is an rclone backend (e.g., rclone:onedrive:/path).

    Args:
        repo_path: Repository path string to check

    Returns:
        True if path is an rclone backend specification.
    """
    return repo_path.startswith("rclone:")


def windows_to_wsl_path(windows_path: str) -> str:
    """Convert a Windows path to WSL path format.

    Examples:
        C:/Users/alice/foo -> /mnt/c/Users/alice/foo
        C:\\Users\\alice\\foo -> /mnt/c/Users/alice/foo
        D:/data -> /mnt/d/data

    Args:
        windows_path: Windows-style path (with drive letter)

    Returns:
        WSL-compatible path under /mnt/
    """
    # Normalize backslashes to forward slashes
    path = windows_path.replace('\\', '/')

    # Check for drive letter (e.g., C:/ or C:)
    if len(path) >= 2 and path[1] == ':':
        drive_letter = path[0].lower()
        rest = path[2:]
        if rest.startswith('/'):
            rest = rest[1:]
        return f"/mnt/{drive_letter}/{rest}"

    # Already a Unix-style path or relative path
    return path


def is_wsl_available() -> bool:
    """Check if WSL is available on this system.

    Returns:
        True if WSL command is available and working.
    """
    if sys.platform != "win32":
        return False

    try:
        result = subprocess.run(
            ["wsl", "--status"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=0x08000000  # CREATE_NO_WINDOW
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def is_cloud_path(path: str) -> bool:
    """Check if path is a cloud destination (e.g., onedrive:, gdrive:).

    Cloud paths have the format 'remote:path' where remote doesn't look like
    a Windows drive letter (e.g., 'C:').

    Args:
        path: Path string to check

    Returns:
        True if path appears to be a cloud/rclone remote path.
    """
    if not path or ':' not in path:
        return False
    # Windows paths like C:\foo have colon at position 1
    # Cloud paths like onedrive:foo have colon after the remote name
    colon_pos = path.index(':')
    # Windows drive letters are single characters (C:, D:, etc.)
    # Cloud remotes are typically longer (onedrive:, gdrive:, s3:, etc.)
    return colon_pos > 1


def has_sync_destinations(repo_config: Dict[str, Any]) -> bool:
    """Check if repository has any sync-to destinations configured.

    Args:
        repo_config: Repository configuration dict

    Returns:
        True if sync-to list is configured and non-empty.
    """
    sync_to = repo_config.get('sync-to', [])
    return bool(sync_to and len(sync_to) > 0)


def get_repo_path(repo_config: Dict[str, Any]) -> str:
    """Get the repository path from config.

    Args:
        repo_config: Repository configuration dict

    Returns:
        Repository path string.
    """
    return repo_config.get('repo', '')


# Valid field names for repository config (for validation)
VALID_REPO_FIELDS = {
    'name', 'repo', 'password', 'password_env', 'password_file', 'password_command',
    'sources', 'exclude', 'exclude_file', 'exclude_if_present',
    'retention', 'prune-interval', 'backup-interval', 'use-vss', 'sync-from', 'sync-to', 'tags', 'one-file-system', 'wsl',
    'skip-if-unchanged',  # Skip backup if no files changed (uses USN Journal or dry-run)
}

REQUIRED_REPO_FIELDS = {'name', 'repo', 'sources'}

# How long to wait before retrying a prune that failed. Prevents a persistently
# failing prune from being retried on every backup run, while still recovering
# well within the (much longer) configured prune-interval.
PRUNE_RETRY_BACKOFF_SECONDS = 6 * 3600


def validate_source_paths(sources: List[str], repo_name: str, wsl: bool = False) -> Tuple[bool, List[str]]:
    """Validate that source paths exist.

    Args:
        sources: List of source paths to validate
        repo_name: Name of the repository (for error messages)
        wsl: True for `wsl: true` repos - their sources are Linux paths that
             cannot be checked from Windows, so validation is skipped

    Returns:
        Tuple of (all_valid, list_of_warning_messages)
    """
    if wsl:
        return True, []
    warnings = []
    for source in sources:
        if not os.path.exists(source):
            warnings.append(f"  Warning: Source path does not exist for '{repo_name}': {source}")
    return len(warnings) == 0, warnings


def load_config(config_path: Optional[str] = None, validate_sources: bool = True) -> Dict[str, Any]:
    """Load and parse the YAML config file.

    Normalizes all paths for the current OS (Windows/Linux).
    Validates field names and required fields, exits with error on unknown fields.
    """
    if config_path is None:
        config_path = CONFIG_FILE
    try:
        with open(config_path, 'r') as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        print(f"Error: Config file not found: {config_path}", file=sys.stderr)
        print(f"  Copy restic-helpers.template.yaml to restic-helpers.yaml and edit it.", file=sys.stderr)
        sys.exit(1)
    except yaml.YAMLError as e:
        print(f"Error: Invalid YAML in {config_path}", file=sys.stderr)
        print(f"  {e}", file=sys.stderr)
        sys.exit(1)

    # Ensure 'settings' key exists (may be None in YAML)
    if 'settings' not in config or config['settings'] is None:
        config['settings'] = {}

    # Validate and normalize each repository
    for repo in config.get('repositories', []):
        repo_name = repo.get('name', '<unnamed>')

        # Check for unknown fields (typos)
        unknown_fields = set(repo.keys()) - VALID_REPO_FIELDS
        if unknown_fields:
            print(f"Error: Unknown field(s) in repository '{repo_name}': {', '.join(sorted(unknown_fields))}", file=sys.stderr)
            print(f"  Valid fields: {', '.join(sorted(VALID_REPO_FIELDS))}", file=sys.stderr)
            sys.exit(1)

        # Check required fields
        missing_fields = REQUIRED_REPO_FIELDS - set(repo.keys())
        if missing_fields:
            print(f"Error: Missing required field(s) in repository '{repo_name}': {', '.join(sorted(missing_fields))}", file=sys.stderr)
            sys.exit(1)

        # Normalize paths for current OS (except rclone: paths and WSL repos)
        use_wsl = repo.get('wsl', False)
        if 'repo' in repo and not is_rclone_repo(repo['repo']):
            repo['repo'] = os.path.normpath(repo['repo'])
        if 'sources' in repo and not use_wsl:
            # Don't normalize WSL sources - they're Linux paths
            repo['sources'] = [os.path.normpath(s) for s in repo['sources']]
        if 'exclude_file' in repo and not use_wsl:
            # Don't normalize WSL exclude_file - they're Linux paths
            repo['exclude_file'] = [os.path.normpath(f) for f in repo['exclude_file']]
        if 'password_file' in repo:
            repo['password_file'] = os.path.normpath(repo['password_file'])

        # Validate source paths exist (optional, but warn if not)
        if validate_sources and 'sources' in repo:
            _, source_warnings = validate_source_paths(repo['sources'], repo_name, wsl=repo.get('wsl', False))
            for warning in source_warnings:
                print(warning, file=sys.stderr)

    return config


class ResticRunner:
    """Handles Restic command execution and configuration."""

    def __init__(self, config_path: Optional[str] = None, skip_config: bool = False):
        self.config = {} if skip_config else load_config(config_path)
        self._restic_not_found_warned = False

    def run(
        self,
        args: List[str],
        env: Optional[Dict[str, str]] = None,
        repo_config: Optional[Dict[str, Any]] = None,
        dry_run: bool = False,
        wait: bool = True,
        capture_output: bool = True,
    ) -> Tuple[bool, str, str, Optional[subprocess.Popen]]:
        """Run a restic command with the given arguments.

        Args:
            args: List of command arguments (without 'restic' prefix)
            env: Environment dict (default: inherit from os.environ)
            repo_config: Repository config dict - if provided, automatically gets
                         password and sets up environment. Mutually exclusive with env.
                         If repo_config has 'wsl: true', runs via WSL.
            dry_run: If True, log command but don't execute
            wait: If True, wait for completion. If False, return Popen process.
            capture_output: If True, capture stdout/stderr. If False, let output flow to terminal.

        Returns:
            (success, stdout, stderr, process) - process is None for sync calls
        """
        use_wsl = repo_config.get('wsl', False) if repo_config else False

        # Handle repo_config - automatically sets up environment with password
        if repo_config is not None:
            if env is not None:
                raise ValueError("Cannot specify both 'env' and 'repo_config'")

            env = os.environ.copy()

            # Set repository path (convert to WSL path if needed)
            repo_path = get_repo_path(repo_config)
            if repo_path:
                if use_wsl and not is_rclone_repo(repo_path):
                    repo_path = windows_to_wsl_path(repo_path)
                env["RESTIC_REPOSITORY"] = repo_path

            # Set password using the lookup chain
            password, password_method = self.get_password(repo_config)
            if password:
                env["RESTIC_PASSWORD"] = password
            elif password_method == "password_file":
                pf = repo_config.get('password_file', '')
                if use_wsl:
                    pf = windows_to_wsl_path(pf)
                env["RESTIC_PASSWORD_FILE"] = pf
            elif password_method == "password_command":
                env["RESTIC_PASSWORD_COMMAND"] = repo_config.get('password_command', '')
            # If no password found, restic may fail or use empty password

        # Build command - use WSL if configured
        if use_wsl:
            # Build environment exports for WSL
            wsl_env_exports = []
            if env and "RESTIC_REPOSITORY" in env:
                # Quote the repository path in case it has special characters
                repo_val = env['RESTIC_REPOSITORY'].replace("'", "'\\''")
                wsl_env_exports.append(f"RESTIC_REPOSITORY='{repo_val}'")
            if env and "RESTIC_PASSWORD" in env:
                # Quote the password in case it has special characters
                pwd_val = env['RESTIC_PASSWORD'].replace("'", "'\\''")
                wsl_env_exports.append(f"RESTIC_PASSWORD='{pwd_val}'")
            if env and "RESTIC_PASSWORD_FILE" in env:
                pf_val = env['RESTIC_PASSWORD_FILE'].replace("'", "'\\''")
                wsl_env_exports.append(f"RESTIC_PASSWORD_FILE='{pf_val}'")

            # Build the command to run inside WSL with proper quoting
            # Use shlex.quote equivalent for each argument
            def shell_quote(s: str) -> str:
                """Quote a string for safe shell usage (single-quote style)."""
                if not s:
                    return "''"
                # If no special chars, return as-is
                if s.isalnum() or all(c in '-_./:=' for c in s if not c.isalnum()):
                    return s
                # Otherwise, wrap in single quotes and escape existing single quotes
                return "'" + s.replace("'", "'\\''") + "'"

            restic_cmd = ["restic"] + [shell_quote(arg) for arg in args]
            wsl_cmd_str = " ".join(restic_cmd)

            if wsl_env_exports:
                wsl_full_cmd = " && ".join([f"export {e}" for e in wsl_env_exports]) + " && " + wsl_cmd_str
            else:
                wsl_full_cmd = wsl_cmd_str

            cmd = ["wsl", "bash", "-c", wsl_full_cmd]
        else:
            cmd = [RESTIC_EXE] + args

        cmd_str = subprocess.list2cmdline(cmd)

        # Build debug string with password masked
        if use_wsl:
            # For WSL, env vars are embedded in the bash command, not passed via env
            # Mask the password in the command string
            if env and "RESTIC_PASSWORD" in env:
                # Mask the password in the WSL command
                pwd_val = env['RESTIC_PASSWORD']
                cmd_str_masked = cmd_str.replace(pwd_val, '***')
            else:
                cmd_str_masked = cmd_str
            env_str = ""  # Don't show env vars - they're not used for WSL
        else:
            # For non-WSL, env vars are passed via subprocess.run(env=...)
            cmd_str_masked = cmd_str
            env_debug = []
            if env:
                if "RESTIC_REPOSITORY" in env:
                    env_debug.append(f"RESTIC_REPOSITORY={env['RESTIC_REPOSITORY']}")
                if "RESTIC_PASSWORD" in env:
                    env_debug.append("RESTIC_PASSWORD=***")
                if "RESTIC_PASSWORD_FILE" in env:
                    env_debug.append(f"RESTIC_PASSWORD_FILE={env['RESTIC_PASSWORD_FILE']}")
                if "RESTIC_PASSWORD_COMMAND" in env:
                    env_debug.append(f"RESTIC_PASSWORD_COMMAND={env['RESTIC_PASSWORD_COMMAND']}")
            env_str = " ".join(env_debug) + " " if env_debug else ""

        if dry_run:
            logging.info(f"[DRY-RUN] Would execute: {env_str}{cmd_str_masked}")
            return True, "", "", None

        logging.debug(f"Executing: {env_str}{cmd_str_masked}")

        try:
            # CREATE_NO_WINDOW prevents console popup on Windows
            creation_flags = 0x08000000 if sys.platform == "win32" else 0

            if wait:
                if capture_output:
                    result = subprocess.run(
                        cmd,
                        env=env if not use_wsl else None,  # WSL handles its own env
                        capture_output=True,
                        text=True,
                        encoding='utf-8',
                        creationflags=creation_flags
                    )
                    # restic >= 0.19 emits fatal errors as JSON on stderr under --json;
                    # convert to plain text so status files / toasts stay readable.
                    return result.returncode == 0, result.stdout, normalize_restic_stderr(result.stderr), None
                else:
                    result = subprocess.run(
                        cmd,
                        env=env if not use_wsl else None,
                        creationflags=creation_flags
                    )
                    return result.returncode == 0, "", "", None
            else:
                # For streaming output - return process for caller to manage
                process = subprocess.Popen(
                    cmd,
                    env=env if not use_wsl else None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    creationflags=creation_flags
                )
                return True, "", "", process

        except FileNotFoundError:
            if use_wsl:
                print("ERROR: 'wsl' not found. Ensure WSL is installed.", file=sys.stderr)
            elif not self._restic_not_found_warned:
                print("ERROR: 'restic' not found. Ensure restic is in your PATH.", file=sys.stderr)
                self._restic_not_found_warned = True
                # Invalidate cached tool info since restic is now missing
                invalidate_tool_cache(RESTIC_EXE)
            return False, "", "restic_not_found", None
        except (subprocess.SubprocessError, OSError) as e:
            return False, "", str(e), None

    def get_password(self, repo_config: Dict[str, Any]) -> Tuple[Optional[str], str]:
        """Get password for a repository using the lookup chain.

        Lookup order:
        1. yaml config: password field (if present, use it)
        2. yaml config: password_env field (name of env var to use)
        3. ENV: RESTIC_PASSWORD_{REPO_NAME}
        4. .env.local: RESTIC_PASSWORD_{REPO_NAME}
        5. .env: RESTIC_PASSWORD_{REPO_NAME}
        6. ENV: RESTIC_PASSWORD
        7. .env.local: RESTIC_PASSWORD
        8. .env: RESTIC_PASSWORD
        9. yaml config: password_file field (return method, not password)
        10. yaml config: password_command field (return method, not password)

        Returns:
            Tuple of (password_string_or_None, method_used)
            Methods: "password", "password_env", "env", "env_local", "env_file",
                     "password_file", "password_command", "none"
        """
        repo_name = repo_config.get('name', '')
        normalized_name = self._normalize_repo_name(repo_name)
        repo_specific_key = f'RESTIC_PASSWORD_{normalized_name}'
        global_key = 'RESTIC_PASSWORD'

        # 1. Check yaml config password field first (explicit config wins)
        password = repo_config.get('password')
        if password:
            return password, "password"

        # 2. Check yaml config password_env field
        password_env_name = repo_config.get('password_env')
        if password_env_name:
            password = os.environ.get(password_env_name)
            if password:
                return password, "password_env"

        # 3. Check ENV for repo-specific key
        password = os.environ.get(repo_specific_key)
        if password:
            return password, "env"

        # Parse .env.local once
        env_local = self._parse_env_file(os.path.join(SCRIPT_DIR, '.env.local'))

        # 4. Check .env.local repo-specific key
        password = env_local.get(repo_specific_key)
        if password:
            return password, "env_local"

        # Parse .env once
        env_file = self._parse_env_file(os.path.join(SCRIPT_DIR, '.env'))

        # 5. Check .env repo-specific key
        password = env_file.get(repo_specific_key)
        if password:
            return password, "env_file"

        # 6. Check ENV for global key
        password = os.environ.get(global_key)
        if password:
            return password, "env"

        # 7. Check .env.local for global key
        password = env_local.get(global_key)
        if password:
            return password, "env_local"

        # 8. Check .env for global key
        password = env_file.get(global_key)
        if password:
            return password, "env_file"

        # 9. Check password_file in config
        if repo_config.get('password_file'):
            return None, "password_file"

        # 10. Check password_command in config
        if repo_config.get('password_command'):
            return None, "password_command"

        # Not found - return None but don't print error here
        # Let caller decide how to handle missing password
        return None, "none"

    def _normalize_repo_name(self, name: str) -> str:
        """Convert repo name to environment variable format.

        Example: 'my-backup' -> 'MY_BACKUP'
        """
        return name.upper().replace('-', '_').replace(' ', '_')

    def _parse_env_file(self, filepath: str) -> Dict[str, str]:
        """Parse env file and return dict of all RESTIC_PASSWORD* keys.

        Uses python-dotenv if available, falls back to simple parsing.
        """
        if not os.path.exists(filepath):
            return {}

        try:
            from dotenv import dotenv_values
            all_vars = dotenv_values(filepath)
            return {k: v for k, v in all_vars.items() if k and v and k.startswith('RESTIC_PASSWORD')}
        except ImportError:
            pass  # Fall back to simple parsing

        # Simple fallback parser
        result = {}
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    if not line.startswith('RESTIC_PASSWORD'):
                        continue
                    key, value = line.split('=', 1)
                    key, value = key.strip(), value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                        value = value[1:-1]
                    result[key] = value
        except (IOError, OSError, UnicodeDecodeError) as e:
            logging.warning(f"Could not parse env file {filepath}: {e}")
        return result

    def check_repo_exists(self, repo_config: Dict[str, Any]) -> Tuple[bool, str]:
        """Check if a repository exists and is accessible.

        Args:
            repo_config: Repository configuration dict

        Returns:
            Tuple of (exists, error_message)
        """
        success, stdout, stderr, _ = self.run(
            ["snapshots", "--json", "--latest", "1"],
            repo_config=repo_config
        )
        if success:
            return True, ""
        elif "no repository found" in stderr.lower() or "does not exist" in stderr.lower():
            return False, "Repository does not exist"
        else:
            return False, stderr.strip()

    def is_repo_locked(self, repo_config: Dict[str, Any]) -> Tuple[bool, int]:
        """Check if a repository has active locks.

        Args:
            repo_config: Repository configuration dict

        Returns:
            Tuple of (is_locked, lock_count)
        """
        success, stdout, stderr, _ = self.run(
            ["list", "locks", "--json"],
            repo_config=repo_config
        )
        if not success:
            # If we can't check locks, assume not locked
            return False, 0

        try:
            if stdout.strip():
                locks = json.loads(stdout)
                return len(locks) > 0, len(locks)
        except (json.JSONDecodeError, TypeError):
            pass

        return False, 0

    def unlock_repository(
        self,
        repo_config: Dict[str, Any],
        dry_run: bool = False,
    ) -> Tuple[bool, str]:
        """Remove stale locks from a repository.

        Runs plain `restic unlock`, which removes only locks restic itself
        considers stale (owner process gone). `--remove-all` is deliberately
        never used, so a lock held by a running backup is left alone.

        Args:
            repo_config: Repository configuration dict
            dry_run: If True, log the command but don't execute

        Returns:
            Tuple of (success, message) - message is stdout on success, stderr on failure
        """
        success, stdout, stderr, _ = self.run(
            ["unlock"],
            repo_config=repo_config,
            dry_run=dry_run,
            capture_output=True
        )
        return success, (stdout if success else stderr).strip()


def is_lock_error(message: Optional[str]) -> bool:
    """Check whether a restic error message indicates a repository lock conflict.

    Args:
        message: stderr text from a failed restic command

    Returns:
        True if the failure was caused by an existing repository lock.
    """
    if not message:
        return False
    lowered = message.lower()
    return "already locked" in lowered or "unable to create lock" in lowered


def format_timestamp_local(time_str: str) -> str:
    """Format an ISO timestamp to local time.

    Args:
        time_str: ISO timestamp string (e.g., "2025-11-22T05:04:01Z" or with timezone)

    Returns:
        Formatted string like "2025-11-22 16:04:01 +1100"
    """
    try:
        # Handle various ISO formats
        if time_str.endswith('Z'):
            dt_utc = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
        else:
            dt_utc = datetime.fromisoformat(time_str)
        dt_local = dt_utc.astimezone()
        return dt_local.strftime("%Y-%m-%d %H:%M:%S %z")
    except (ValueError, TypeError, AttributeError):
        return time_str


def format_timestamp_utc(time_str: str) -> str:
    """Format an ISO timestamp to UTC (Zulu) time.

    Args:
        time_str: ISO timestamp string (e.g., "2025-11-22T05:04:01Z")

    Returns:
        Formatted string like "2025-11-22 05:04:01Z"
    """
    try:
        if time_str.endswith('Z'):
            dt_utc = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
        else:
            dt_utc = datetime.fromisoformat(time_str)
        return dt_utc.strftime("%Y-%m-%d %H:%M:%S") + "Z"
    except (ValueError, TypeError, AttributeError):
        return time_str


def get_pythonw_exe() -> str:
    """Get path to pythonw.exe for background execution (no console window).

    Finds pythonw.exe in the same directory as the current Python interpreter,
    regardless of how Python was invoked (python.exe, py.exe, python3.exe, etc.).

    Returns:
        Path to pythonw.exe if it exists, otherwise sys.executable.
    """
    if sys.platform != "win32":
        return sys.executable

    python_dir = Path(sys.executable).parent
    pythonw_exe = python_dir / "pythonw.exe"

    if pythonw_exe.exists():
        return str(pythonw_exe)
    else:
        logging.warning("pythonw.exe not found, using python.exe (console may be visible)")
        return sys.executable


def is_admin() -> bool:
    """Check if the current process is running with Administrator privileges.

    Returns:
        True if running as Administrator, False otherwise.
    """
    if sys.platform != "win32":
        # On non-Windows, check if running as root
        return os.geteuid() == 0 if hasattr(os, 'geteuid') else False

    try:
        import ctypes
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except (AttributeError, OSError):
        return False


def is_task_registered(task_name: str) -> bool:
    """Check if a Windows Task Scheduler task is registered.

    Args:
        task_name: Name of the scheduled task

    Returns:
        True if task exists, False otherwise.
    """
    if sys.platform != "win32":
        # On Unix, we'd check cron/systemd - not implemented
        return False

    try:
        result = subprocess.run(
            ["schtasks", "/query", "/TN", task_name],
            capture_output=True,
            text=True,
            creationflags=0x08000000  # CREATE_NO_WINDOW
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return False


def register_scheduled_task(
    task_name: str,
    script_path: str,
    interval_minutes: int,
    extra_args: Optional[List[str]] = None,
    run_elevated: bool = False
) -> bool:
    """Register a script to run periodically via Windows Task Scheduler.

    Args:
        task_name: Name for the scheduled task
        script_path: Absolute path to the Python script
        interval_minutes: How often to run (in minutes)
        extra_args: List of additional arguments to pass to the script
        run_elevated: If True, run with highest privileges (admin)

    Returns:
        True if registration succeeded, False otherwise.
    """
    if sys.platform != "win32":
        print("Task Scheduler is only supported on Windows.")
        print("On other platforms, use cron or systemd to schedule tasks.")
        return False

    pythonw_exe = get_pythonw_exe()

    # Build the action command
    action = f'"{pythonw_exe}" "{script_path}" --scheduled'
    if extra_args:
        action += ' ' + ' '.join(extra_args)

    cmd = [
        "schtasks", "/create",
        "/tn", task_name,
        "/tr", action,
        "/sc", "minute",
        "/mo", str(interval_minutes),
        "/f"  # Force overwrite if exists
    ]

    if run_elevated:
        cmd.extend(["/rl", "highest"])

    print(f"Registering task '{task_name}' to run every {interval_minutes} minutes...")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            print(f"Successfully registered '{task_name}'")
            return True
        else:
            print(f"Failed to register task: {result.stderr}")
            return False
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as e:
        print(f"Error registering task: {e}")
        return False


def unregister_scheduled_task(task_name: str) -> bool:
    """Unregister a Windows Task Scheduler task.

    Args:
        task_name: Name of the task to remove

    Returns:
        True if task was removed or didn't exist, False on error.
    """
    if sys.platform != "win32":
        print("Task Scheduler is only supported on Windows.")
        return False

    try:
        # Check if task exists first
        check_result = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name],
            capture_output=True,
            text=True,
            creationflags=0x08000000  # CREATE_NO_WINDOW
        )

        if check_result.returncode != 0:
            print(f"Task '{task_name}' not found (already unregistered)")
            return True

        # Delete the task
        result = subprocess.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            capture_output=True,
            text=True,
            creationflags=0x08000000  # CREATE_NO_WINDOW
        )

        if result.returncode == 0:
            print(f"Successfully unregistered '{task_name}'")
            return True
        else:
            print(f"Failed to unregister '{task_name}': {result.stderr.strip()}")
            return False

    except (FileNotFoundError, subprocess.SubprocessError, OSError) as e:
        print(f"Error unregistering '{task_name}': {e}")
        return False


class RcloneSyncRunner:
    """Handles rclone sync operations for syncing restic repos to cloud."""

    def __init__(self):
        self._warned_remotes = set()

    @staticmethod
    def get_destination_id(dest_config: Dict[str, Any]) -> str:
        """Generate a unique identifier for a sync destination.

        Args:
            dest_config: Destination configuration dict

        Returns:
            A string identifier like 'rclone:onedrive:mybackups'
        """
        dest_type = dest_config.get('type', 'unknown')
        if dest_type == 'rclone':
            return f"rclone:{dest_config.get('remote-path', 'unknown')}"
        return f"{dest_type}:unknown"

    def check_rclone_remote_configured(self, remote_name: str) -> bool:
        """Check if an rclone remote is configured.

        Args:
            remote_name: Name of the remote (e.g., 'onedrive')

        Returns:
            True if remote is configured, False otherwise.
        """
        try:
            creation_flags = 0x08000000 if sys.platform == "win32" else 0
            result = subprocess.run(
                [RCLONE_EXE, "listremotes"],
                capture_output=True,
                text=True,
                encoding='utf-8',
                creationflags=creation_flags
            )
            if result.returncode != 0:
                return False
            configured_remotes = [line.rstrip(':') for line in result.stdout.strip().split('\n') if line]
            return remote_name in configured_remotes
        except FileNotFoundError:
            if 'rclone' not in self._warned_remotes:
                logging.error("rclone not found. Install from https://rclone.org/downloads/")
                self._warned_remotes.add('rclone')
            return False
        except (subprocess.SubprocessError, OSError) as e:
            logging.error(f"Error checking rclone remotes: {e}")
            return False

    def validate_sync_paths(
        self,
        source_path: str,
        dest_config: Dict[str, Any]
    ) -> Tuple[bool, str]:
        """Validate source and destination paths for safety.

        Prevents potentially destructive syncs (e.g., syncing to wrong location).

        Args:
            source_path: Local source directory to sync FROM
            dest_config: Destination configuration dict

        Returns:
            Tuple of (is_valid, error_message)
        """
        dest_type = dest_config.get('type', '')
        remote_path = dest_config.get('remote-path', '')

        # Source must exist and be a directory
        if not os.path.isdir(source_path):
            return False, f"Source path does not exist or is not a directory: {source_path}"

        # Source must not be empty string
        if not source_path.strip():
            return False, "Source path cannot be empty"

        # Destination must be specified
        if not remote_path:
            return False, "Destination remote-path is required"

        # For rclone destinations, verify the remote:path format
        if dest_type == 'rclone':
            if ':' not in remote_path:
                return False, f"Invalid rclone path format (expected 'remote:path'): {remote_path}"

            # Don't sync to root of remote (safety check)
            remote_name, remote_subpath = remote_path.split(':', 1)
            if not remote_subpath or remote_subpath == '/':
                return False, f"Cannot sync to root of remote '{remote_name}' - specify a subdirectory"

        return True, ""

    def sync(
        self,
        source_path: str,
        dest_config: Dict[str, Any],
        quiet: bool = False,
        dry_run: bool = False
    ) -> Tuple[bool, str]:
        """Sync local directory to a remote destination using rclone sync.

        Args:
            source_path: Local source directory to sync
            dest_config: Destination configuration dict
            quiet: If True, minimal output (for scheduled runs)
            dry_run: If True, simulate without making changes

        Returns:
            (success, error_message) tuple
        """
        dest_type = dest_config.get('type', 'unknown')
        remote_path = dest_config.get('remote-path', '')

        if dest_type != 'rclone':
            return False, f"Unsupported sync type: {dest_type}"

        # Validate paths for safety
        is_valid, validation_error = self.validate_sync_paths(source_path, dest_config)
        if not is_valid:
            return False, validation_error

        # Verify remote is configured
        remote_name = remote_path.split(':')[0] if ':' in remote_path else remote_path
        if not self.check_rclone_remote_configured(remote_name):
            return False, f"rclone remote '{remote_name}' not configured"

        # Build rclone sync command
        cmd = [RCLONE_EXE, "sync", source_path, remote_path]

        # Add sync args from config
        sync_args = dest_config.get('sync-args', [])
        if sync_args:
            cmd.extend(sync_args)

        # Add dry-run if requested
        if dry_run:
            cmd.append("--dry-run")

        # Add progress unless quiet
        if not quiet:
            cmd.append("--progress")

        cmd_display = subprocess.list2cmdline(cmd)
        logging.debug(f"Executing: {cmd_display}")

        if dry_run and not quiet:
            print(f"[DRY-RUN] Would execute: {cmd_display}")

        try:
            creation_flags = 0x08000000 if sys.platform == "win32" else 0

            if quiet:
                # Scheduled mode: capture output, hide window
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    creationflags=creation_flags
                )
                if result.returncode == 0:
                    return True, ""
                else:
                    error_msg = result.stderr.strip() or result.stdout.strip() or f"rclone exited with code {result.returncode}"
                    return False, error_msg
            else:
                # Interactive mode: let output flow to terminal
                result = subprocess.run(cmd)
                if result.returncode == 0:
                    return True, ""
                else:
                    return False, f"rclone exited with code {result.returncode}"

        except KeyboardInterrupt:
            logging.warning("Sync interrupted")
            return False, "Sync interrupted by user"
        except FileNotFoundError:
            return False, "rclone not found in PATH"
        except (subprocess.SubprocessError, OSError) as e:
            return False, str(e)


def _load_status_file() -> Dict[str, Any]:
    """Load the entire status file.

    Returns:
        Full status dict, or empty dict if file doesn't exist.
    """
    if not os.path.exists(STATUS_FILE):
        return {}
    try:
        with open(STATUS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        logging.warning(f"Could not load status file: {e}")
        return {}


def _save_status_file(status: Dict[str, Any]) -> None:
    """Save status file atomically (write to temp, then rename).

    Args:
        status: Full status dict to save.
    """
    try:
        # Write to temp file first
        temp_file = STATUS_FILE + ".tmp"
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump(status, f, indent=2)
        # Atomic rename (on Windows, need to remove target first)
        if sys.platform == "win32" and os.path.exists(STATUS_FILE):
            os.replace(temp_file, STATUS_FILE)
        else:
            os.rename(temp_file, STATUS_FILE)
    except IOError as e:
        logging.error(f"Could not save status file: {e}")


def load_cloud_sync_status() -> Dict[str, Any]:
    """Load cloud sync status from the status file.

    Returns:
        Dict mapping repo names to their sync status, or empty dict if not found.
    """
    status = _load_status_file()
    return status.get("cloud_sync", {})


def update_cloud_sync_status(
    repo_name: str,
    dest_id: str,
    success: bool,
    error: Optional[str] = None
) -> None:
    """Update the cloud sync status for a repository destination.

    Args:
        repo_name: Name of the repository
        dest_id: Destination identifier (e.g., 'rclone:onedrive:mybackups')
        success: Whether the sync succeeded
        error: Error message if sync failed
    """
    status = _load_status_file()
    if "cloud_sync" not in status:
        status["cloud_sync"] = {}

    # Key is now repo_name:dest_id to support multiple destinations
    key = f"{repo_name}:{dest_id}"
    status["cloud_sync"][key] = {
        "last_sync": datetime.now(timezone.utc).isoformat(),
        "success": success,
        "dest_id": dest_id,
        "error": error
    }
    _save_status_file(status)


def get_sync_status_for_destination(repo_name: str, dest_id: str) -> Optional[Dict[str, Any]]:
    """Get the sync status for a specific destination.

    Args:
        repo_name: Name of the repository
        dest_id: Destination identifier

    Returns:
        Status dict or None if not found.
    """
    cloud_status = load_cloud_sync_status()
    key = f"{repo_name}:{dest_id}"
    return cloud_status.get(key)


def cleanup_status_file(valid_repo_names: List[str]) -> None:
    """Remove status entries for repos that no longer exist in config.

    Args:
        valid_repo_names: List of repo names currently in config.
    """
    status = _load_status_file()
    changed = False

    if "cloud_sync" in status:
        # Keys are composite: "repo_name:dest_id" - check if repo_name prefix is valid
        def is_valid_key(key: str) -> bool:
            for repo_name in valid_repo_names:
                if key == repo_name or key.startswith(f"{repo_name}:"):
                    return True
            return False

        stale_keys = [key for key in status["cloud_sync"] if not is_valid_key(key)]
        for key in stale_keys:
            del status["cloud_sync"][key]
            logging.debug(f"Cleaned up stale status for '{key}'")
            changed = True

    if "prune" in status:
        stale_keys = [key for key in status["prune"] if key not in valid_repo_names]
        for key in stale_keys:
            del status["prune"][key]
            logging.debug(f"Cleaned up stale prune status for '{key}'")
            changed = True

    # Note: "backup" section no longer used - we query restic directly for snapshot times

    if changed:
        _save_status_file(status)


def _parse_status_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO timestamp from the status file, tolerating bad data."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (ValueError, TypeError, AttributeError):
        return None


def _get_prune_entry(repo_name: str) -> Dict[str, Any]:
    """Get the raw prune status entry for a repository (empty dict if none)."""
    status = _load_status_file()
    entry = status.get("prune", {}).get(repo_name, {})
    return entry if isinstance(entry, dict) else {}


def get_last_prune_time(repo_name: str) -> Optional[datetime]:
    """Get the last *successful* prune time for a repository.

    Failed attempts must not count, otherwise a prune that fails (e.g. blocked
    by a stale lock) would reset the interval clock and not be retried for a
    full prune-interval.

    Args:
        repo_name: Name of the repository

    Returns:
        datetime of last successful prune, or None if never pruned successfully.
    """
    entry = _get_prune_entry(repo_name)

    last_success = _parse_status_timestamp(entry.get("last_success"))
    if last_success is not None:
        return last_success

    # Backwards compatibility: entries written before 'last_success' existed
    # only carry 'last_prune', which is trustworthy when that attempt succeeded.
    if entry.get("success", True):
        return _parse_status_timestamp(entry.get("last_prune"))

    return None


def get_last_prune_attempt(repo_name: str) -> Tuple[Optional[datetime], bool]:
    """Get the last prune attempt time and whether it succeeded.

    Args:
        repo_name: Name of the repository

    Returns:
        Tuple of (attempt_time, succeeded). attempt_time is None if never attempted.
    """
    entry = _get_prune_entry(repo_name)
    return _parse_status_timestamp(entry.get("last_prune")), bool(entry.get("success", True))


def update_prune_status(repo_name: str, success: bool, error: Optional[str] = None) -> None:
    """Update the prune status for a repository.

    'last_prune' records the attempt; 'last_success' records the last time the
    prune actually succeeded and is what drives the prune interval.

    Args:
        repo_name: Name of the repository
        success: Whether the prune succeeded
        error: Error message if prune failed
    """
    status = _load_status_file()
    if "prune" not in status:
        status["prune"] = {}

    now = datetime.now(timezone.utc).isoformat()
    previous = status["prune"].get(repo_name, {})
    previous_success = previous.get("last_success") if isinstance(previous, dict) else None

    status["prune"][repo_name] = {
        "last_prune": now,
        "last_success": now if success else previous_success,
        "success": success,
        "error": error
    }
    _save_status_file(status)


_BACKUP_STAT_KEYS = ("files_new", "files_changed", "files_unmodified", "data_added",
                     "total_bytes_processed", "duration_seconds")


def update_backup_status(
    repo_name: str,
    success: bool,
    error: Optional[str] = None,
    snapshot_id: Optional[str] = None,
    files_new: Optional[int] = None,
    files_changed: Optional[int] = None,
    files_unmodified: Optional[int] = None,
    data_added: Optional[int] = None,
    total_bytes_processed: Optional[int] = None,
    timestamp: Optional[str] = None,
    skipped: bool = False,
    duration_seconds: Optional[float] = None
) -> None:
    """Update the backup status for a repository (per-repo, not per-source).

    One snapshot = one repo entry, regardless of how many sources were included.

    Args:
        repo_name: Name of the repository
        success: Whether the backup succeeded
        error: Error message if backup failed
        snapshot_id: Short ID of the created snapshot (if successful)
        files_new: Number of new files backed up
        files_changed: Number of changed files backed up
        files_unmodified: Number of unchanged files
        data_added: Bytes of new data added to repository
        total_bytes_processed: Total bytes processed during backup
        timestamp: Optional ISO timestamp to use (for consistent timestamps across updates)
        skipped: Whether backup was skipped due to no changes detected
        duration_seconds: Wall-clock seconds restic reported for the backup (total_duration)

    Note:
        - last_backup is only updated on SUCCESS when not skipped (used for health checks)
        - last_backup_attempt is always updated (tracks when we tried/checked)
        - This ensures failed/skipped backups don't make health checks think we're up-to-date
    """
    status = _load_status_file()
    if "backup" not in status:
        status["backup"] = {}

    key = repo_name  # Per-repo key (not per-source)
    now = timestamp or datetime.now(timezone.utc).isoformat()

    # Get existing entry or create new one
    existing = status["backup"].get(key, {})

    # Build updated entry
    entry = {
        "last_backup_attempt": now,
        "last_backup_success": success,
        "last_backup_error": error,
        "skipped": skipped,
    }

    # Only update last_backup timestamp on SUCCESS when not skipped
    # (skipped means we checked but found no changes, so no new snapshot was created)
    if success and not skipped:
        entry["last_backup"] = now
        entry["snapshot_id"] = snapshot_id
        # Store stats on success
        if files_new is not None:
            entry["files_new"] = files_new
        if files_changed is not None:
            entry["files_changed"] = files_changed
        if files_unmodified is not None:
            entry["files_unmodified"] = files_unmodified
        if data_added is not None:
            entry["data_added"] = data_added
        if total_bytes_processed is not None:
            entry["total_bytes_processed"] = total_bytes_processed
        if duration_seconds is not None:
            entry["duration_seconds"] = duration_seconds
        # Clear has_changes since we just backed up
        entry["last_check_has_changes"] = False
    elif success and skipped:
        # Preserve last_backup from previous successful backup (no new snapshot created)
        if "last_backup" in existing:
            entry["last_backup"] = existing["last_backup"]
        if "snapshot_id" in existing:
            entry["snapshot_id"] = existing["snapshot_id"]
        # Preserve stats from last successful backup
        for stat_key in _BACKUP_STAT_KEYS:
            if stat_key in existing:
                entry[stat_key] = existing[stat_key]
        # Clear has_changes since we verified no changes
        entry["last_check_has_changes"] = False
    else:
        # On failure, preserve the last successful backup time
        if "last_backup" in existing:
            entry["last_backup"] = existing["last_backup"]
        if "snapshot_id" in existing:
            entry["snapshot_id"] = existing["snapshot_id"]
        # Preserve stats from last successful backup
        for stat_key in _BACKUP_STAT_KEYS:
            if stat_key in existing:
                entry[stat_key] = existing[stat_key]

    # Preserve last_check info
    if "last_check" in existing:
        entry["last_check"] = existing["last_check"]
    if "last_check_has_changes" in existing and not success:
        # Preserve has_changes on failure (we still know about the changes)
        entry["last_check_has_changes"] = existing["last_check_has_changes"]

    status["backup"][key] = entry
    _save_status_file(status)


def get_backup_status(repo_name: str, source: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Get backup status for a repository.

    Args:
        repo_name: Name of the repository
        source: Optional specific source path (if None, returns first matching repo entry)

    Returns:
        Status dict or None if not found.
    """
    status = _load_status_file()
    backup_status = status.get("backup", {})

    if source:
        key = f"{repo_name}:{source}"
        return backup_status.get(key)
    else:
        # Return any entry for this repo
        for key, val in backup_status.items():
            if key.startswith(f"{repo_name}:"):
                return val
        return None


def get_all_backup_errors() -> List[Dict[str, Any]]:
    """Get all backup errors from the status file.

    Returns:
        List of dicts with repo, error, and timestamp for each failure.
        (per-repo status, not per-source)
    """
    status = _load_status_file()
    backup_status = status.get("backup", {})
    errors = []

    for repo_name, val in backup_status.items():
        if not val.get("last_backup_success", True):
            errors.append({
                "repo": repo_name,
                "error": val.get("last_backup_error", "Unknown error"),
                "last_backup": val.get("last_backup"),
                "last_attempt": val.get("last_backup_attempt")
            })

    return errors


def update_sync_from_status(
    repo_name: str,
    source: str,
    destination: str,
    success: bool,
    error: Optional[str] = None
) -> None:
    """Update the sync-from status for a repository.

    Args:
        repo_name: Name of the repository
        source: Source path that was synced from
        destination: Destination path that was synced to
        success: Whether the sync succeeded
        error: Error message if sync failed
    """
    status = _load_status_file()
    if "sync_from" not in status:
        status["sync_from"] = {}

    key = f"{repo_name}:{source}:{destination}"
    status["sync_from"][key] = {
        "last_sync": datetime.now(timezone.utc).isoformat(),
        "success": success,
        "error": error
    }
    _save_status_file(status)


def get_sync_from_errors() -> List[Dict[str, Any]]:
    """Get all sync-from errors from the status file.

    Returns:
        List of dicts with repo, source, destination, error info.
    """
    status = _load_status_file()
    sync_status = status.get("sync_from", {})
    errors = []

    for key, val in sync_status.items():
        if not val.get("success", True):
            parts = key.split(":", 2)
            errors.append({
                "key": key,
                "repo": parts[0] if len(parts) > 0 else "unknown",
                "source": parts[1] if len(parts) > 1 else "unknown",
                "destination": parts[2] if len(parts) > 2 else "unknown",
                "error": val.get("error", "Unknown error"),
                "last_sync": val.get("last_sync")
            })

    return errors


def should_prune(repo_config: Dict[str, Any], default_interval_seconds: int = 4 * 7 * 24 * 3600) -> Tuple[bool, Optional[int], Optional[int]]:
    """Check if a repository should be pruned based on its prune interval.

    Args:
        repo_config: Repository configuration dict
        default_interval_seconds: Default prune interval if not specified (4 weeks)

    Returns:
        Tuple of (should_prune, elapsed_seconds, interval_seconds)
        - should_prune: True if prune should run
        - elapsed_seconds: Seconds since last successful prune (None if never pruned)
        - interval_seconds: Configured interval (0 if disabled)
    """
    repo_name = repo_config.get('name', '')

    # Get configured interval (default 4 weeks)
    interval_str = repo_config.get('prune-interval', '')
    interval_seconds = parse_interval(interval_str, default_seconds=default_interval_seconds)

    # If interval is 0, pruning is disabled
    if interval_seconds == 0:
        return False, None, 0

    now = datetime.now(timezone.utc)

    # Interval is measured from the last *successful* prune
    last_prune = get_last_prune_time(repo_name)
    elapsed = int((now - last_prune).total_seconds()) if last_prune is not None else None

    if elapsed is not None and elapsed < interval_seconds:
        return False, elapsed, interval_seconds

    # Prune is due. Back off if the previous attempt failed, so a persistently
    # failing prune retries periodically instead of on every backup run.
    last_attempt, attempt_succeeded = get_last_prune_attempt(repo_name)
    if last_attempt is not None and not attempt_succeeded:
        backoff = min(PRUNE_RETRY_BACKOFF_SECONDS, interval_seconds)
        if (now - last_attempt).total_seconds() < backoff:
            return False, elapsed, interval_seconds

    return True, elapsed, interval_seconds


def format_duration(seconds: int) -> str:
    """Format duration in seconds to human-readable string.

    Args:
        seconds: Duration in seconds

    Returns:
        Human-readable string like "5d", "2w", "3h"
    """
    if seconds >= 7 * 24 * 3600:
        weeks = seconds // (7 * 24 * 3600)
        return f"{weeks}w"
    elif seconds >= 24 * 3600:
        days = seconds // (24 * 3600)
        return f"{days}d"
    elif seconds >= 3600:
        hours = seconds // 3600
        return f"{hours}h"
    elif seconds >= 60:
        minutes = seconds // 60
        return f"{minutes}m"
    else:
        return f"{seconds}s"


def parse_snapshot_time(time_str: str) -> Optional[datetime]:
    """Parse a restic snapshot timestamp.

    Restic emits nanosecond precision ("2024-12-11T10:30:00.123456789+11:00")
    but datetime.fromisoformat() accepts at most microseconds, so the
    fractional part is truncated to 6 digits.

    Args:
        time_str: Snapshot 'time' field

    Returns:
        Parsed datetime, or None if absent/unparsable.
    """
    if not time_str:
        return None

    if '.' in time_str:
        base, frac_and_tz = time_str.split('.', 1)
        # Find where the timezone starts (+/- after the decimal)
        for i, c in enumerate(frac_and_tz):
            if c in '+-' and i > 0:
                time_str = f"{base}.{frac_and_tz[:i][:6]}{frac_and_tz[i:]}"
                break
        else:
            # No timezone offset (e.g. trailing 'Z' or naive)
            frac = frac_and_tz[:-1] if frac_and_tz.endswith('Z') else frac_and_tz
            suffix = 'Z' if frac_and_tz.endswith('Z') else ''
            time_str = f"{base}.{frac[:6]}{suffix}"

    try:
        return datetime.fromisoformat(time_str.replace('Z', '+00:00'))
    except (ValueError, TypeError) as e:
        logging.debug(f"Error parsing snapshot time {time_str!r}: {e}")
        return None


def newest_snapshot(snapshots: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """Return the most recent snapshot from a `restic snapshots --json` list.

    `--latest N` returns N snapshots PER path/host GROUP, not N overall, and
    the groups are not ordered by time. Indexing [0] therefore picks an
    arbitrary group - which silently reports a stale backup time as soon as a
    repo has more than one set of source paths.

    Args:
        snapshots: Parsed snapshot dicts (may be empty or None)

    Returns:
        The snapshot with the newest parsable 'time'. If no time parses, the
        first snapshot is returned so callers still get something usable.
    """
    if not snapshots:
        return None

    newest = None
    newest_time = None
    for snap in snapshots:
        snap_time = parse_snapshot_time(snap.get('time', ''))
        if snap_time is not None and (newest_time is None or snap_time > newest_time):
            newest, newest_time = snap, snap_time

    return newest if newest is not None else snapshots[0]


def get_latest_snapshot_time(runner: 'ResticRunner', repo_config: Dict[str, Any]) -> Optional[datetime]:
    """Query restic for the latest snapshot timestamp.

    This provides the actual last backup time from restic itself,
    making restic the single source of truth for backup state.

    Args:
        runner: ResticRunner instance for executing commands
        repo_config: Repository configuration dict

    Returns:
        datetime of latest snapshot, or None if no snapshots or error.
    """
    success, stdout, stderr, _ = runner.run(
        ["snapshots", "--json", "--latest", "1"],
        repo_config=repo_config
    )
    if not success or not stdout.strip():
        return None

    try:
        latest = newest_snapshot(json.loads(stdout))
    except json.JSONDecodeError as e:
        logging.debug(f"Error parsing snapshots JSON: {e}")
        return None

    if not latest:
        return None
    return parse_snapshot_time(latest.get('time', ''))


def should_backup(
    runner: 'ResticRunner',
    repo_config: Dict[str, Any],
    tolerance: float = 0.05
) -> Tuple[bool, Optional[int], int]:
    """Check if a repository should be backed up based on its backup interval.

    Queries restic directly for the latest snapshot time, making restic
    the single source of truth for backup state.

    Uses a tolerance (default 5%) to handle timing drift from schedulers.
    For example, with a 15m interval and 5% tolerance, backup runs if >= 14m15s elapsed.
    This prevents edge cases where scheduler timing and backup duration cause skips.

    Args:
        runner: ResticRunner instance for querying restic
        repo_config: Repository configuration dict
        tolerance: Fraction of interval to use as tolerance (default 0.05 = 5%)

    Returns:
        Tuple of (should_backup, elapsed_seconds, interval_seconds)
        - should_backup: True if backup should run
        - elapsed_seconds: Seconds since last backup (None if never backed up)
        - interval_seconds: Configured interval (0 means always backup)
    """
    # Get configured interval (default 0 = always backup, no interval)
    interval_str = repo_config.get('backup-interval', '')
    interval_seconds = parse_interval(interval_str, default_seconds=0)

    # If interval is 0, always backup (no throttling)
    if interval_seconds == 0:
        return True, None, 0

    # Query restic for latest snapshot time (single source of truth)
    last_backup = get_latest_snapshot_time(runner, repo_config)
    if last_backup is None:
        # No snapshots yet - should backup
        return True, None, interval_seconds

    now = datetime.now(timezone.utc)
    elapsed = (now - last_backup).total_seconds()

    # Apply tolerance: backup if >= 95% of interval has elapsed
    threshold = interval_seconds * (1 - tolerance)
    return elapsed >= threshold, int(elapsed), interval_seconds


def show_toast_notification(title: str, message: str) -> None:
    """Show a Windows toast notification using PowerShell.

    Args:
        title: Notification title
        message: Notification message body
    """
    if sys.platform != "win32":
        # On non-Windows, just print to console
        print(f"{title}: {message}")
        return

    # Escape special characters for PowerShell
    title = title.replace('"', '`"').replace("'", "''")
    message = message.replace('"', '`"').replace("'", "''")

    ps_script = f'''
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

$template = @"
<toast>
    <visual>
        <binding template="ToastText02">
            <text id="1">{title}</text>
            <text id="2">{message}</text>
        </binding>
    </visual>
</toast>
"@

$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($template)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("Restic Backup").Show($toast)
'''
    try:
        creation_flags = 0x08000000  # CREATE_NO_WINDOW
        result = subprocess.run(
            ["powershell", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            creationflags=creation_flags
        )
        if result.returncode != 0:
            print(f"Toast failed: {result.stderr}")
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as e:
        print(f"Could not show notification: {e}")
        print(f"Title: {title}")
        print(f"Message: {message}")


def parse_interval(interval_str: str, default_seconds: int = 3600) -> int:
    """Parse interval string (e.g., '60m', '1h', '1d', '4w') to seconds.

    Supported suffixes:
        s - seconds (e.g., '30s')
        m - minutes (e.g., '60m')
        h - hours (e.g., '24h')
        d - days (e.g., '7d')
        w - weeks (e.g., '4w')

    Args:
        interval_str: Interval string with optional unit suffix
        default_seconds: Default value if interval_str is empty/None

    Returns:
        Interval in seconds, or 0 if interval_str is '0' or 'never'
    """
    if not interval_str:
        return default_seconds
    interval_str = str(interval_str).strip().lower()

    # Special values to disable
    if interval_str in ('0', 'never', 'disabled', 'off'):
        return 0

    if interval_str.endswith('w'):
        return int(interval_str[:-1]) * 7 * 24 * 3600
    elif interval_str.endswith('d'):
        return int(interval_str[:-1]) * 24 * 3600
    elif interval_str.endswith('h'):
        return int(interval_str[:-1]) * 3600
    elif interval_str.endswith('m'):
        return int(interval_str[:-1]) * 60
    elif interval_str.endswith('s'):
        return int(interval_str[:-1])
    else:
        return int(interval_str)  # assume seconds


def format_size(size_bytes: int) -> str:
    """Format size in bytes to human readable string.

    Args:
        size_bytes: Size in bytes

    Returns:
        Human-readable size string (e.g., "1.5 GB")
    """
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024*1024*1024):.2f} GB"
    elif size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024*1024):.2f} MB"
    elif size_bytes >= 1024:
        return f"{size_bytes / 1024:.2f} KB"
    else:
        return f"{size_bytes} B"


def diagnose_rclone_issues(dest_id: str) -> List[str]:
    """Run rclone diagnostics when sync failures are detected.

    Performs several checks:
    1. Verifies rclone is installed and in PATH
    2. Lists configured remotes to verify the target remote exists
    3. Attempts to access the remote to verify authentication

    Args:
        dest_id: Destination ID like "rclone:onedrive:mybackups/..." or just "onedrive:mybackups"

    Returns:
        List of diagnostic messages.
    """
    diagnostics = []

    # Extract remote name from dest_id
    if dest_id.startswith('rclone:'):
        remote_path = dest_id[7:]  # Strip "rclone:" prefix
    else:
        remote_path = dest_id

    remote_name = remote_path.split(':')[0] if ':' in remote_path else remote_path

    # Check 1: Is rclone in PATH?
    try:
        creation_flags = 0x08000000 if sys.platform == "win32" else 0
        result = subprocess.run(
            [RCLONE_EXE, "version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creation_flags
        )
        if result.returncode == 0:
            version_line = result.stdout.strip().split('\n')[0]
            diagnostics.append(f"  rclone: OK ({version_line})")
        else:
            diagnostics.append(f"  rclone: FAILED to run (exit {result.returncode})")
            return diagnostics
    except FileNotFoundError:
        diagnostics.append("  rclone: NOT FOUND in PATH")
        return diagnostics
    except subprocess.TimeoutExpired:
        diagnostics.append("  rclone: TIMEOUT running 'rclone version'")
        return diagnostics
    except (subprocess.SubprocessError, OSError) as e:
        diagnostics.append(f"  rclone: ERROR - {e}")
        return diagnostics

    # Check 2: List configured remotes
    try:
        result = subprocess.run(
            [RCLONE_EXE, "listremotes"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creation_flags
        )
        if result.returncode == 0:
            remotes = [r.rstrip(':') for r in result.stdout.strip().split('\n') if r]
            if remote_name in remotes:
                diagnostics.append(f"  remote '{remote_name}': configured")
            else:
                diagnostics.append(f"  remote '{remote_name}': NOT CONFIGURED!")
                diagnostics.append(f"  available remotes: {', '.join(remotes) if remotes else '(none)'}")
                return diagnostics
        else:
            diagnostics.append(f"  listremotes: FAILED (exit {result.returncode})")
            return diagnostics
    except subprocess.TimeoutExpired:
        diagnostics.append("  listremotes: TIMEOUT")
        return diagnostics
    except (subprocess.SubprocessError, OSError) as e:
        diagnostics.append(f"  listremotes: ERROR - {e}")
        return diagnostics

    # Check 3: Try to list the remote root (verifies auth)
    try:
        result = subprocess.run(
            [RCLONE_EXE, "lsd", f"{remote_name}:", "--max-depth", "1"],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=creation_flags
        )
        if result.returncode == 0:
            diagnostics.append(f"  remote access: OK")
        else:
            diagnostics.append(f"  remote access: FAILED")
            if result.stderr:
                for line in result.stderr.strip().split('\n')[:5]:
                    diagnostics.append(f"    {line}")
    except subprocess.TimeoutExpired:
        diagnostics.append("  remote access: TIMEOUT (auth may have expired)")
    except (subprocess.SubprocessError, OSError) as e:
        diagnostics.append(f"  remote access: ERROR - {e}")

    return diagnostics


# =============================================================================
# OPTIMIZATION FUNCTIONS
# Fast interval checks, skip-if-unchanged, and cached health checks
# =============================================================================

# USN Journal reason codes we care about (file content/metadata changes)
USN_REASON_DATA_OVERWRITE = 0x00000001
USN_REASON_DATA_EXTEND = 0x00000002
USN_REASON_DATA_TRUNCATION = 0x00000004
USN_REASON_NAMED_DATA_OVERWRITE = 0x00000010
USN_REASON_NAMED_DATA_EXTEND = 0x00000020
USN_REASON_NAMED_DATA_TRUNCATION = 0x00000040
USN_REASON_FILE_CREATE = 0x00000100
USN_REASON_FILE_DELETE = 0x00000200
USN_REASON_RENAME_NEW_NAME = 0x00002000
USN_REASON_SECURITY_CHANGE = 0x00000800
USN_REASON_BASIC_INFO_CHANGE = 0x00008000  # attributes, timestamps

# Combined mask for "file changed" reasons (excludes security/timestamp-only changes)
USN_CHANGE_REASONS = (
    USN_REASON_DATA_OVERWRITE | USN_REASON_DATA_EXTEND | USN_REASON_DATA_TRUNCATION |
    USN_REASON_NAMED_DATA_OVERWRITE | USN_REASON_NAMED_DATA_EXTEND | USN_REASON_NAMED_DATA_TRUNCATION |
    USN_REASON_FILE_CREATE | USN_REASON_FILE_DELETE | USN_REASON_RENAME_NEW_NAME
)


def update_last_check(
    repo_name: str,
    source: str,
    has_changes: bool
) -> None:
    """Update the last_check timestamp and has_changes flag.

    Used by skip-if-unchanged feature to track when we last checked for changes
    and whether changes were detected.

    Args:
        repo_name: Name of the repository
        source: Source path that was checked
        has_changes: Whether changes were detected
    """
    status = _load_status_file()
    if "backup" not in status:
        status["backup"] = {}

    key = f"{repo_name}:{source}"
    now = datetime.now(timezone.utc).isoformat()

    # Get existing entry or create new one
    existing = status["backup"].get(key, {})

    # Update check info while preserving backup info
    existing["last_check"] = now
    existing["last_check_has_changes"] = has_changes

    status["backup"][key] = existing
    _save_status_file(status)


def get_last_backup_time_from_status(
    repo_name: str
) -> Optional[datetime]:
    """Get the last successful backup time from the status file.

    This is faster than querying restic directly and is used for
    interval checking optimization.

    Uses per-repo keys (not per-source) since one backup creates one snapshot
    regardless of how many sources are included.

    Args:
        repo_name: Name of the repository

    Returns:
        datetime of last successful backup, or None if not found.
    """
    status = _load_status_file()
    key = repo_name  # Per-repo key
    backup_info = status.get("backup", {}).get(key, {})

    last_backup_str = backup_info.get("last_backup")
    if last_backup_str:
        try:
            return datetime.fromisoformat(last_backup_str.replace('Z', '+00:00'))
        except ValueError:
            return None
    return None


def get_last_check_info(
    repo_name: str,
    source: str
) -> Tuple[Optional[datetime], bool]:
    """Get the last check time and has_changes flag from status file.

    Used by skip-if-unchanged to determine if we need to re-check for changes.

    Args:
        repo_name: Name of the repository
        source: Source path

    Returns:
        Tuple of (last_check_datetime, has_changes_flag)
        Returns (None, False) if no check info exists.
    """
    status = _load_status_file()
    key = f"{repo_name}:{source}"
    backup_info = status.get("backup", {}).get(key, {})

    last_check_str = backup_info.get("last_check")
    has_changes = backup_info.get("last_check_has_changes", False)

    last_check = None
    if last_check_str:
        try:
            last_check = datetime.fromisoformat(last_check_str.replace('Z', '+00:00'))
        except ValueError:
            pass

    return last_check, has_changes


def is_ntfs_volume(path: str) -> bool:
    """Check if a path is on an NTFS volume.

    Used to determine if USN Journal is available for change detection.

    Args:
        path: File or directory path to check

    Returns:
        True if path is on NTFS volume, False otherwise.
    """
    if sys.platform != "win32":
        return False

    try:
        import ctypes

        # Extract drive letter
        if len(path) < 2:
            return False

        # Handle various path formats
        if path.startswith('//') or path.startswith('\\\\'):
            # UNC path - not local NTFS
            return False

        drive = os.path.splitdrive(path)[0]
        if not drive:
            return False

        drive = drive.rstrip(':') + ':\\'

        # Get volume information
        fs_type = ctypes.create_unicode_buffer(32)
        result = ctypes.windll.kernel32.GetVolumeInformationW(
            drive, None, 0, None, None, None, fs_type, 32
        )

        if result == 0:
            return False

        return fs_type.value.upper() == 'NTFS'

    except (OSError, AttributeError, ValueError):
        return False


def usn_journal_available(path: str) -> Tuple[bool, Optional[str]]:
    """Check if USN Journal is enabled and accessible for volume.

    Requires admin privileges to query USN Journal.

    Args:
        path: Path to check (drive letter extracted automatically)

    Returns:
        Tuple of (available, error_message)
        - available: True if USN Journal is available
        - error_message: Error description if not available, None otherwise
    """
    if platform.system() != 'Windows':
        return False, "USN Journal only available on Windows"

    # Extract drive letter from path
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if not drive:
        return False, "Cannot determine drive letter"

    try:
        creation_flags = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
        result = subprocess.run(
            ['fsutil', 'usn', 'queryjournal', drive],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creation_flags
        )

        if result.returncode == 0 and 'Usn Journal ID' in result.stdout:
            return True, None

        # Check for access denied (not running as admin)
        if 'access is denied' in result.stderr.lower():
            return False, "Access denied (requires admin)"

        # Journal not enabled or other error
        return False, f"USN Journal not enabled on {drive}"

    except subprocess.TimeoutExpired:
        return False, "Timeout querying USN Journal"
    except FileNotFoundError:
        return False, "fsutil not found"
    except (subprocess.SubprocessError, OSError) as e:
        return False, str(e)


def get_change_detection_method(
    repo_config: Dict[str, Any],
    source: str
) -> str:
    """Determine the best change detection method for a source.

    Args:
        repo_config: Repository configuration dict
        source: Source path to check

    Returns:
        Always 'dry-run' - restic backup --dry-run for change detection.

    Note:
        USN Journal was considered but disabled because:
        - fsutil usn readjournal returns changes for the ENTIRE drive
        - No path filtering: file names + parent FRNs only, not full paths
        - Resolving parent FRNs to paths requires MFT parsing (complex, slow)
        - Background Windows activity (temp files, logs) causes constant
          false positives, making USN useless as an optimization
        - dry-run correctly filters by source path (~30s but accurate)

        The USN functions remain for potential future use if we implement
        proper path filtering via Windows API or MFT parsing.
    """
    # Always use dry-run for now - it correctly filters by source path
    # See docstring note for why USN is disabled
    return 'dry-run'


def parse_backup_errors(output: str) -> Dict[str, Any]:
    """Count restic error events in `backup --json` output.

    Restic emits one {"message_type": "error", ...} line per file it could
    not read and still exits 3 with a snapshot that is missing those files.
    Restic interleaves these with stdout/stderr, so pass whatever was captured.

    Args:
        output: Combined stdout/stderr from restic backup --json

    Returns:
        {"count": <number of error events>, "first_item": <path of the first
        error's "item", or None>}
    """
    count = 0
    first_item = None
    for line in (output or "").split('\n'):
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if data.get('message_type') != 'error':
            continue
        count += 1
        if first_item is None:
            first_item = data.get('item') or None
    return {"count": count, "first_item": first_item}


def parse_backup_json_output(stdout: str) -> Dict[str, Any]:
    """Parse restic backup --json output for summary stats.

    Restic outputs multiple JSON lines during backup. The summary
    is the line with message_type="summary".

    Args:
        stdout: Full stdout from restic backup --json

    Returns:
        Dict with keys: files_new, files_changed, files_unmodified,
        data_added, total_bytes_processed, snapshot_id
        Returns empty dict if no summary found or on parse error.
    """
    if not stdout:
        return {}

    for line in stdout.strip().split('\n'):
        line = line.strip()
        if not line:
            continue

        try:
            data = json.loads(line)
            if data.get('message_type') == 'summary':
                return {
                    'files_new': data.get('files_new', 0),
                    'files_changed': data.get('files_changed', 0),
                    'files_unmodified': data.get('files_unmodified', 0),
                    'data_added': data.get('data_added', 0),
                    'total_bytes_processed': data.get('total_bytes_processed', 0),
                    'snapshot_id': data.get('snapshot_id'),
                    # total_duration: restic >= 0.17; backup_start/end: restic >= 0.19
                    'total_duration': data.get('total_duration'),
                    'backup_start': data.get('backup_start'),
                    'backup_end': data.get('backup_end'),
                }
        except json.JSONDecodeError:
            continue

    return {}


def backup_has_changes(stats: Dict[str, Any]) -> bool:
    """Check if backup stats indicate any file changes.

    Args:
        stats: Dict from parse_backup_json_output()

    Returns:
        True if there are new or changed files, False otherwise.
    """
    files_new = stats.get('files_new', 0)
    files_changed = stats.get('files_changed', 0)
    return files_new > 0 or files_changed > 0


def normalize_restic_stderr(stderr: Optional[str]) -> str:
    """Replace restic >= 0.19 JSON ``exit_error`` lines with their plain message.

    When ``--json`` is passed, restic 0.19+ writes fatal errors to stderr as
    ``{"message_type":"exit_error","code":N,"message":"..."}``. Callers store
    and display stderr verbatim (status file, toasts, logs), so convert those
    lines back to readable text. All other lines are preserved as-is.

    Args:
        stderr: Raw stderr from restic (may be None/empty)

    Returns:
        Normalized stderr text, stripped of surrounding whitespace.
    """
    if not stderr:
        return ""

    normalized_lines = []
    for line in stderr.splitlines():
        stripped = line.strip()
        if stripped.startswith('{') and '"exit_error"' in stripped:
            try:
                data = json.loads(stripped)
                if data.get('message_type') == 'exit_error' and data.get('message'):
                    normalized_lines.append(str(data['message']))
                    continue
            except json.JSONDecodeError:
                pass
        normalized_lines.append(line)

    return "\n".join(normalized_lines).strip()


def parse_check_json_output(stdout: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse ``restic check --json`` output (restic >= 0.18).

    The check command emits one ``message_type="summary"`` line:
    ``{"num_errors":N,"broken_packs":[...]|null,"suggest_repair_index":bool,"suggest_prune":bool}``

    Args:
        stdout: Full stdout from restic check --json

    Returns:
        Dict with keys num_errors, broken_packs (list), suggest_repair_index,
        suggest_prune — or None if no summary line was found (older restic,
        or output was not JSON).
    """
    if not stdout:
        return None

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if data.get('message_type') != 'summary':
            continue
        return {
            'num_errors': int(data.get('num_errors') or 0),
            'broken_packs': list(data.get('broken_packs') or []),
            'suggest_repair_index': bool(data.get('suggest_repair_index', False)),
            'suggest_prune': bool(data.get('suggest_prune', False)),
        }

    return None


def format_check_result(summary: Dict[str, Any]) -> Tuple[bool, str]:
    """Turn a parsed ``check --json`` summary into (passed, human message).

    Args:
        summary: Dict from parse_check_json_output()

    Returns:
        Tuple of (check_passed, message). The message names the error and
        broken-pack counts and the repair commands restic itself suggests.
    """
    num_errors = summary.get('num_errors', 0)
    broken_packs = summary.get('broken_packs', [])

    if num_errors == 0 and not broken_packs:
        return True, "Repository check passed"

    parts = [f"Repository check found {num_errors} error(s)"]
    if broken_packs:
        parts.append(f"{len(broken_packs)} broken pack(s)")

    suggestions = []
    if summary.get('suggest_repair_index'):
        suggestions.append("restic repair index")
    if summary.get('suggest_prune'):
        suggestions.append("restic prune")

    message = ", ".join(parts)
    if suggestions:
        message += f" — suggested: {' then '.join(suggestions)}"
    return False, message


def get_repository_health_from_status(
    repo_name: str,
    stale_minutes: int,
    sources: Optional[List[str]] = None
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Get repository health status from the status file (fast check).

    This reads from the cached status file instead of querying restic,
    providing near-instant health checks.

    Falls back to change_checks if backup entry is missing but sources had
    recent checks with no changes (i.e., backup was skipped because nothing changed).

    Args:
        repo_name: Name of the repository
        stale_minutes: Consider stale if no backup within this many minutes
        sources: Optional list of source paths (for fallback to change_checks)

    Returns:
        Tuple of (is_healthy, status_message, backup_info)
        - is_healthy: True if last backup is within threshold
        - status_message: Human-readable status string
        - backup_info: Full backup status dict, or None if not found
    """
    status = _load_status_file()
    backup_status = status.get("backup", {})
    change_checks = status.get("change_checks", {})

    # Look for per-repo key (new format: backup[repo_name])
    latest_info = backup_status.get(repo_name)
    latest_time = None

    if latest_info:
        # Determine which timestamp to use for freshness:
        # - If last attempt succeeded AND was skipped → use last_backup_attempt (we verified no changes)
        # - If last attempt succeeded AND ran backup → use last_backup (actual snapshot time)
        # - If last attempt failed → use last_backup (last SUCCESSFUL backup, ignore failed attempt)
        last_success = latest_info.get("last_backup_success", True)
        was_skipped = latest_info.get("skipped", False)

        if last_success and was_skipped:
            # Skipped backup = we checked and found no changes, repo is fresh
            freshness_str = latest_info.get("last_backup_attempt")
        else:
            # Use last actual backup (whether last attempt succeeded or failed)
            freshness_str = latest_info.get("last_backup")

        if freshness_str:
            try:
                latest_time = datetime.fromisoformat(
                    freshness_str.replace('Z', '+00:00')
                )
            except ValueError:
                latest_time = None

    # Fallback: if no backup entry but we have sources, check change_checks
    # This handles repos that always skip (no changes detected)
    if latest_time is None and sources:
        all_sources_checked_recently = True
        latest_check_time = None

        for source in sources:
            key = f"{repo_name}:{source}"
            check_info = change_checks.get(key)

            if not check_info:
                all_sources_checked_recently = False
                break

            # If source has changes pending, it's not healthy (needs backup)
            if check_info.get('has_changes', True):
                all_sources_checked_recently = False
                break

            last_check_str = check_info.get('last_check')
            if last_check_str:
                try:
                    check_time = datetime.fromisoformat(
                        last_check_str.replace('Z', '+00:00')
                    )
                    if latest_check_time is None or check_time > latest_check_time:
                        latest_check_time = check_time
                except ValueError:
                    pass

        if all_sources_checked_recently and latest_check_time:
            latest_time = latest_check_time
            # Create a synthetic backup_info for the return value
            latest_info = {
                'last_backup_attempt': latest_check_time.isoformat(),
                'skipped': True,
                'last_check_has_changes': False
            }

    if latest_time is None:
        return False, "No status data (use --thorough)", None

    # Calculate age for freshness check (check time)
    now = datetime.now(timezone.utc)
    age_seconds = (now - latest_time).total_seconds()
    age_minutes = int(age_seconds / 60)

    def format_age(minutes: int) -> str:
        """Format age in minutes to human-readable string."""
        if minutes < 60:
            return f"{minutes}m"
        elif minutes < 1440:
            hours = minutes // 60
            mins = minutes % 60
            return f"{hours}h {mins}m"
        else:
            days = minutes // 1440
            hours = (minutes % 1440) // 60
            return f"{days}d {hours}h"

    check_age_str = format_age(age_minutes)

    # Get last actual backup time (different from check time if skipped)
    last_backup_str = latest_info.get("last_backup") if latest_info else None
    if last_backup_str:
        try:
            backup_time = datetime.fromisoformat(
                last_backup_str.replace('Z', '+00:00')
            )
            backup_age_seconds = (now - backup_time).total_seconds()
            backup_age_minutes = int(backup_age_seconds / 60)
            backup_age_str = format_age(backup_age_minutes)
        except ValueError:
            backup_age_str = "unknown"
    else:
        backup_age_str = "unknown"

    is_healthy = age_minutes <= stale_minutes

    if is_healthy:
        status_msg = f"OK (cached, changes checked {check_age_str} ago, backup {backup_age_str} ago)"
    else:
        threshold_str = f"{stale_minutes // 60}h" if stale_minutes >= 60 else f"{stale_minutes}m"
        status_msg = f"STALE (changes checked {check_age_str} ago, backup {backup_age_str} ago, threshold: {threshold_str}, cached)"

    return is_healthy, status_msg, latest_info


# =============================================================================
# MULTI-SOURCE CHANGE DETECTION HELPERS
# Functions for tracking changes per-source and coordinating multi-source backups
# =============================================================================


def _is_check_fresh(
    info: Dict[str, Any],
    last_backup_time: Optional[datetime]
) -> bool:
    """Check if a cached change_check result is fresh (checked after last backup).

    A check is "fresh" if last_check > last_backup. Stale checks (before backup)
    cannot be trusted - files may have changed since the backup.

    Args:
        info: The change_checks entry for a source
        last_backup_time: When the last backup occurred (None if never backed up)

    Returns:
        True if the cached result is fresh and can be trusted
    """
    if not last_backup_time:
        return False  # No backup = can't compare, treat as stale

    last_check_str = info.get('last_check')
    if not last_check_str:
        return False  # No check timestamp = stale

    try:
        last_check_time = datetime.fromisoformat(
            last_check_str.replace('Z', '+00:00')
        )
        return last_check_time > last_backup_time
    except ValueError:
        return False


def has_any_source_changes(repo_name: str, sources: List[str]) -> bool:
    """Check if ANY source has fresh cached has_changes=True.

    Only returns True if:
    - has_changes=True AND
    - last_check > last_backup (the check is fresh, not stale)

    If the check is stale (before last backup), we can't trust it.

    Args:
        repo_name: Name of the repository
        sources: List of source paths

    Returns:
        True if any source has fresh cached has_changes=True
    """
    status = _load_status_file()
    change_checks = status.get('change_checks', {})
    backup_status = status.get('backup', {})

    # Get last backup time
    last_backup_time = None
    backup_info = backup_status.get(repo_name, {})
    last_backup_str = backup_info.get('last_backup')
    if last_backup_str:
        try:
            last_backup_time = datetime.fromisoformat(
                last_backup_str.replace('Z', '+00:00')
            )
        except ValueError:
            pass

    for source in sources:
        key = f"{repo_name}:{source}"
        info = change_checks.get(key, {})

        if info.get('has_changes', False):
            # Only trust if the check is fresh (after last backup)
            if _is_check_fresh(info, last_backup_time):
                return True
            # Stale has_changes=True - ignore it, will need re-check

    return False


def get_sources_needing_check(repo_name: str, sources: List[str]) -> List[str]:
    """Get sources that need change detection (dry-run check).

    Only skip sources where we KNOW changes exist (fresh has_changes=True):
    - Fresh + has_changes=True: Skip - we already know backup is needed

    Need to check sources where:
    - No cached data exists
    - Stale data (last_check <= last_backup) - can't trust it
    - Fresh + has_changes=False - files might have changed since last_check!

    The only benefit of caching is avoiding re-checks when we know
    changes are pending but backup hasn't run yet (e.g., backup failed).

    Args:
        repo_name: Name of the repository
        sources: List of source paths

    Returns:
        List of source paths that need to be checked for changes.
    """
    status = _load_status_file()
    change_checks = status.get('change_checks', {})
    backup_status = status.get('backup', {})

    # Get last backup time for this repo (per-repo key)
    last_backup_time = None
    backup_info = backup_status.get(repo_name, {})
    last_backup_str = backup_info.get('last_backup')
    if last_backup_str:
        try:
            last_backup_time = datetime.fromisoformat(
                last_backup_str.replace('Z', '+00:00')
            )
        except ValueError:
            pass

    need_check = []
    for source in sources:
        key = f"{repo_name}:{source}"
        info = change_checks.get(key, {})

        # Only skip if we have FRESH has_changes=True
        # (we already know changes exist, no point re-checking)
        if info.get('has_changes', False) and _is_check_fresh(info, last_backup_time):
            logging.debug(
                f"[check] Skipping re-check for {source}: "
                f"fresh has_changes=True (changes already detected)"
            )
            continue

        # All other cases need checking:
        # - No data
        # - Stale data (last_check <= last_backup)
        # - Fresh has_changes=False (files might have changed since last_check)
        need_check.append(source)

    return need_check


def clear_change_flags(repo_name: str, sources: List[str], timestamp: Optional[str] = None) -> None:
    """Clear has_changes flags for all sources after successful backup.

    Called after backup creates a snapshot - all changes are now backed up.
    Preserves USN tracking info (last_usn, usn_journal_id) for next check.
    Sets detection_method='backup' since we just ran an actual backup.

    Args:
        repo_name: Name of the repository
        sources: List of source paths to clear
        timestamp: Optional ISO timestamp to use (for consistent timestamps across updates)
    """
    status = _load_status_file()
    change_checks = status.setdefault('change_checks', {})
    now = timestamp or datetime.now(timezone.utc).isoformat()

    for source in sources:
        key = f"{repo_name}:{source}"
        if key in change_checks:
            # Preserve existing USN tracking info
            existing = change_checks[key]
            existing['has_changes'] = False
            existing['last_check'] = now
            # Set detection_method to 'backup' since we just ran actual backup
            existing['detection_method'] = 'backup'
            # Keep: last_usn, usn_journal_id
        else:
            change_checks[key] = {
                'has_changes': False,
                'last_check': now,
                'detection_method': 'backup'
            }

    _save_status_file(status)


def update_source_check(
    repo_name: str,
    source: str,
    has_changes: bool,
    detection_method: str = 'dry-run',
    last_usn: Optional[int] = None,
    usn_journal_id: Optional[int] = None
) -> None:
    """Update change detection result for a single source.

    Args:
        repo_name: Repository name
        source: Source path
        has_changes: Whether changes were detected
        detection_method: 'usn' or 'dry-run'
        last_usn: Current USN number (for next check)
        usn_journal_id: Journal ID (to detect journal reset)
    """
    status = _load_status_file()
    change_checks = status.setdefault('change_checks', {})

    key = f"{repo_name}:{source}"
    entry = {
        'last_check': datetime.now(timezone.utc).isoformat(),
        'has_changes': has_changes,
        'detection_method': detection_method
    }

    if detection_method == 'usn':
        if last_usn is not None:
            entry['last_usn'] = last_usn
        if usn_journal_id is not None:
            entry['usn_journal_id'] = usn_journal_id

    change_checks[key] = entry
    _save_status_file(status)


def get_last_usn_info(repo_name: str, source: str) -> Tuple[Optional[int], Optional[int]]:
    """Get last USN and journal ID for a source.

    Returns: (last_usn, usn_journal_id) - both None if not tracked
    """
    status = _load_status_file()
    key = f"{repo_name}:{source}"
    info = status.get('change_checks', {}).get(key, {})

    return info.get('last_usn'), info.get('usn_journal_id')


def get_usn_journal_id(drive: str) -> Optional[int]:
    """Get the current USN Journal ID for a drive.

    Args:
        drive: Drive letter (e.g., 'C:' or 'C')

    Returns:
        Journal ID as integer, or None if unavailable.
    """
    if sys.platform != "win32":
        return None

    # Normalize drive letter
    drive = drive.rstrip(':\\').upper()
    if not drive:
        return None

    try:
        creation_flags = 0x08000000  # CREATE_NO_WINDOW
        result = subprocess.run(
            ['fsutil', 'usn', 'queryjournal', f'{drive}:'],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creation_flags
        )

        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if 'Usn Journal ID' in line:
                    # Format: "Usn Journal ID      : 0x01db4..."
                    parts = line.split(':')
                    if len(parts) >= 2:
                        try:
                            return int(parts[1].strip(), 16)
                        except ValueError:
                            return None
        return None

    except (subprocess.TimeoutExpired, FileNotFoundError, subprocess.SubprocessError, OSError):
        return None


def check_usn_changes(
    path: str,
    since_usn: Optional[int] = None,
    since_time: Optional[datetime] = None
) -> Tuple[bool, List[str], Optional[int]]:
    """Query USN Journal for changes in path since last check.

    Uses fsutil to enumerate USN records.

    Args:
        path: Directory path to check for changes
        since_usn: Last known USN number (preferred, more reliable)
        since_time: Fallback - check for changes since this time (unused currently)

    Returns: (has_changes, list_of_changed_files, current_usn)
        - has_changes: True if any files under path were modified
        - list_of_changed_files: Up to 100 changed file paths (for logging)
        - current_usn: Current USN to save for next check (None on error)
    """
    if platform.system() != 'Windows':
        return True, [], None  # Fallback to dry-run on non-Windows

    path = os.path.abspath(path)
    drive = os.path.splitdrive(path)[0]
    if not drive:
        return True, [], None

    drive = drive.rstrip(':')

    try:
        creation_flags = 0x08000000  # CREATE_NO_WINDOW

        # Get current USN for next time
        current_usn = None
        journal_result = subprocess.run(
            ['fsutil', 'usn', 'queryjournal', f'{drive}:'],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creation_flags
        )

        if journal_result.returncode == 0:
            for line in journal_result.stdout.splitlines():
                if 'Next Usn' in line:
                    parts = line.split(':')
                    if len(parts) >= 2:
                        try:
                            current_usn = int(parts[1].strip(), 16)
                        except ValueError:
                            pass
                        break

        # If we have a since_usn, use readjournal to get changes since that USN
        if since_usn is not None and current_usn is not None:
            # Use readjournal with startusn parameter to read changes since last check
            # fsutil usn readjournal <drive> startusn=<usn>
            read_result = subprocess.run(
                ['fsutil', 'usn', 'readjournal', f'{drive}:', f'startusn={since_usn}'],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=creation_flags
            )

            if read_result.returncode != 0:
                logging.debug(f"USN readjournal failed: {read_result.stderr}")
                return True, [], current_usn  # Assume changes on error

            # Check if any record has a relevant change reason
            # Note: fsutil reads entire drive journal, no path filtering available
            for line in read_result.stdout.splitlines():
                if ':' not in line:
                    continue
                field_name, field_value = line.split(':', 1)
                if field_name.strip() == 'Reason':
                    hex_value = field_value.strip().split(':')[0].split()[0]
                    try:
                        if int(hex_value, 16) & USN_CHANGE_REASONS:
                            return True, [], current_usn  # Found a change
                    except (ValueError, IndexError):
                        pass

            return False, [], current_usn  # No relevant changes

        # No since_usn - first run, assume changes exist
        return True, [], current_usn

    except subprocess.TimeoutExpired:
        logging.warning("USN Journal query timed out")
        return True, [], None
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as e:
        logging.debug(f"USN Journal error: {e}")
        return True, [], None


# =============================================================================
# PER-REPO BACKUP STATUS (for multi-source support)
# =============================================================================


def should_backup_per_repo(
    repo_name: str,
    interval_seconds: int,
    tolerance: float = 0.05
) -> Tuple[bool, Optional[int]]:
    """Check if backup interval has elapsed for a repository.

    Uses per-repo status (not per-source). This is the NEW function for
    multi-source support. Reads from status file for fast checks.

    Also considers last_check if no changes were found (check counts as activity).

    Args:
        repo_name: Name of the repository
        interval_seconds: Backup interval in seconds (0 means always backup)
        tolerance: Fraction of interval to use as tolerance (default 5%)

    Returns:
        Tuple of (should_backup, elapsed_seconds)
        - should_backup: True if interval has elapsed
        - elapsed_seconds: Seconds since last activity, or None if not found
    """
    # If no interval configured, always backup
    if interval_seconds == 0:
        return True, None

    status = _load_status_file()
    backup_info = status.get('backup', {}).get(repo_name, {})
    change_checks = status.get('change_checks', {})

    # Get last backup time (per-repo)
    last_backup = None
    last_backup_str = backup_info.get('last_backup')
    if last_backup_str:
        try:
            last_backup = datetime.fromisoformat(last_backup_str.replace('Z', '+00:00'))
        except ValueError:
            pass

    # Get most recent check time where has_changes=False
    # (if we checked and found no changes, that counts as "handled")
    latest_no_change_check = None
    for key, info in change_checks.items():
        if key.startswith(f"{repo_name}:") and not info.get('has_changes', True):
            check_time_str = info.get('last_check')
            if check_time_str:
                try:
                    check_time = datetime.fromisoformat(check_time_str.replace('Z', '+00:00'))
                    if latest_no_change_check is None or check_time > latest_no_change_check:
                        latest_no_change_check = check_time
                except ValueError:
                    pass

    # Effective last activity = max(last_backup, latest_no_change_check)
    effective_time = last_backup
    if latest_no_change_check:
        if effective_time is None or latest_no_change_check > effective_time:
            effective_time = latest_no_change_check

    if effective_time is None:
        return True, None  # No data, should backup

    elapsed = (datetime.now(timezone.utc) - effective_time).total_seconds()
    threshold = interval_seconds * (1 - tolerance)

    return elapsed >= threshold, int(elapsed)


# Alias for backwards compatibility with tests expecting utils.should_backup(repo_name, interval_seconds=...)
# Note: This shadows the original should_backup() which takes runner + repo_config
# The original is still available for use in restic-start-backups.py via direct call
_original_should_backup = should_backup  # Save reference to original


def should_backup(
    repo_name_or_runner,
    repo_config_or_interval: Union[Dict[str, Any], int, None] = None,
    tolerance: float = 0.05,
    interval_seconds: Optional[int] = None
) -> Union[Tuple[bool, Optional[int]], Tuple[bool, Optional[int], int]]:
    """Check if a repository should be backed up.

    This is a compatibility wrapper that handles both old and new call signatures:
    - Old: should_backup(runner, repo_config) -> (bool, Optional[int], int)
    - New: should_backup(repo_name, interval_seconds=...) -> (bool, Optional[int])

    The new signature uses per-repo status from the status file for fast checks.
    """
    # New signature: should_backup("repo-name", interval_seconds=900)
    if isinstance(repo_name_or_runner, str) and interval_seconds is not None:
        return should_backup_per_repo(repo_name_or_runner, interval_seconds, tolerance)

    # Also handle: should_backup("repo-name", 900)
    if isinstance(repo_name_or_runner, str) and isinstance(repo_config_or_interval, int):
        return should_backup_per_repo(repo_name_or_runner, repo_config_or_interval, tolerance)

    # Old signature: should_backup(runner, repo_config)
    # Delegate to original function
    return _original_should_backup(repo_name_or_runner, repo_config_or_interval, tolerance)


def get_repository_health(repo_name: str, stale_minutes: int) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Get health status for a repository from cached data.

    Uses per-repo status key (not per-source).

    Args:
        repo_name: Name of the repository
        stale_minutes: Consider stale if no backup within this many minutes

    Returns:
        Tuple of (is_healthy, status_message, backup_info)
    """
    status = _load_status_file()
    backup_info = status.get('backup', {}).get(repo_name, {})

    if not backup_info:
        return False, "No backup data", None

    last_backup_str = backup_info.get('last_backup')
    if not last_backup_str:
        return False, "Never backed up", backup_info

    try:
        last_backup = datetime.fromisoformat(last_backup_str.replace('Z', '+00:00'))
    except ValueError:
        return False, "Invalid backup timestamp", backup_info

    age_minutes = (datetime.now(timezone.utc) - last_backup).total_seconds() / 60

    # Format age for display
    if age_minutes < 60:
        age_str = f"{int(age_minutes)}m"
    elif age_minutes < 1440:
        hours = int(age_minutes // 60)
        mins = int(age_minutes % 60)
        age_str = f"{hours}h {mins}m"
    else:
        days = int(age_minutes // 1440)
        hours = int((age_minutes % 1440) // 60)
        age_str = f"{days}d {hours}h"

    is_healthy = age_minutes <= stale_minutes
    status_msg = f"{age_str} ago"

    return is_healthy, status_msg, backup_info
