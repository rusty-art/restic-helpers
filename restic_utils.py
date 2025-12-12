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

    Args:
        require_rclone: If True, also check for rclone availability

    Returns:
        Tuple of (all_tools_available, list_of_error_messages)
    """
    errors = []

    # Check restic
    restic_ok, restic_result = check_tool_available(RESTIC_EXE)
    if not restic_ok:
        errors.append(f"ERROR: {restic_result}")
        errors.append(get_restic_install_instructions())
    else:
        logging.debug(f"Found restic: {restic_result}")

    # Check rclone if required
    if require_rclone:
        rclone_ok, rclone_result = check_tool_available(RCLONE_EXE)
        if not rclone_ok:
            errors.append(f"ERROR: {rclone_result}")
            errors.append(get_rclone_install_instructions())
        else:
            logging.debug(f"Found rclone: {rclone_result}")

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
}

REQUIRED_REPO_FIELDS = {'name', 'repo', 'sources'}


def validate_source_paths(sources: List[str], repo_name: str) -> Tuple[bool, List[str]]:
    """Validate that source paths exist.

    Args:
        sources: List of source paths to validate
        repo_name: Name of the repository (for error messages)

    Returns:
        Tuple of (all_valid, list_of_warning_messages)
    """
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
            _, source_warnings = validate_source_paths(repo['sources'], repo_name)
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

        # Build debug info with relevant environment variables (not password)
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
            logging.info(f"[DRY-RUN] Would execute: {env_str}{cmd_str}")
            return True, "", "", None

        logging.debug(f"Executing: {env_str}{cmd_str}")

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
                    return result.returncode == 0, result.stdout, result.stderr, None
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


def get_last_prune_time(repo_name: str) -> Optional[datetime]:
    """Get the last successful prune time for a repository.

    Args:
        repo_name: Name of the repository

    Returns:
        datetime of last prune, or None if never pruned.
    """
    status = _load_status_file()
    prune_status = status.get("prune", {}).get(repo_name, {})
    last_prune_str = prune_status.get("last_prune")

    if not last_prune_str:
        return None

    try:
        return datetime.fromisoformat(last_prune_str.replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None


def update_prune_status(repo_name: str, success: bool, error: Optional[str] = None) -> None:
    """Update the prune status for a repository.

    Args:
        repo_name: Name of the repository
        success: Whether the prune succeeded
        error: Error message if prune failed
    """
    status = _load_status_file()
    if "prune" not in status:
        status["prune"] = {}

    status["prune"][repo_name] = {
        "last_prune": datetime.now(timezone.utc).isoformat(),
        "success": success,
        "error": error
    }
    _save_status_file(status)


def update_backup_status(
    repo_name: str,
    source: str,
    success: bool,
    error: Optional[str] = None,
    snapshot_id: Optional[str] = None
) -> None:
    """Update the backup status for a repository source.

    Args:
        repo_name: Name of the repository
        source: Source path that was backed up
        success: Whether the backup succeeded
        error: Error message if backup failed
        snapshot_id: Short ID of the created snapshot (if successful)
    """
    status = _load_status_file()
    if "backup" not in status:
        status["backup"] = {}

    key = f"{repo_name}:{source}"
    status["backup"][key] = {
        "last_backup": datetime.now(timezone.utc).isoformat(),
        "success": success,
        "error": error,
        "snapshot_id": snapshot_id
    }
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
        List of dicts with repo, source, error, and timestamp for each failure.
    """
    status = _load_status_file()
    backup_status = status.get("backup", {})
    errors = []

    for key, val in backup_status.items():
        if not val.get("success", True):
            parts = key.split(":", 1)
            repo_name = parts[0]
            source = parts[1] if len(parts) > 1 else "unknown"
            errors.append({
                "repo": repo_name,
                "source": source,
                "error": val.get("error", "Unknown error"),
                "last_backup": val.get("last_backup")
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
        - elapsed_seconds: Seconds since last prune (None if never pruned)
        - interval_seconds: Configured interval (0 if disabled)
    """
    repo_name = repo_config.get('name', '')

    # Get configured interval (default 4 weeks)
    interval_str = repo_config.get('prune-interval', '')
    interval_seconds = parse_interval(interval_str, default_seconds=default_interval_seconds)

    # If interval is 0, pruning is disabled
    if interval_seconds == 0:
        return False, None, 0

    # Check last prune time
    last_prune = get_last_prune_time(repo_name)
    if last_prune is None:
        # Never pruned - should prune
        return True, None, interval_seconds

    now = datetime.now(timezone.utc)
    elapsed = (now - last_prune).total_seconds()

    return elapsed >= interval_seconds, int(elapsed), interval_seconds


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
        snapshots = json.loads(stdout)
        if not snapshots:
            return None

        # Handle timezone format: "2024-12-11T10:30:00.123456789+11:00"
        # Python's fromisoformat() only handles up to 6 decimal places (microseconds)
        time_str = snapshots[0]['time']

        # Truncate nanoseconds to microseconds if present
        if '.' in time_str:
            base, frac_and_tz = time_str.split('.', 1)
            # Find where timezone starts (+ or - after the decimal)
            for i, c in enumerate(frac_and_tz):
                if c in '+-' and i > 0:
                    frac = frac_and_tz[:i][:6]  # max 6 digits for microseconds
                    tz = frac_and_tz[i:]
                    time_str = f"{base}.{frac}{tz}"
                    break

        return datetime.fromisoformat(time_str.replace('Z', '+00:00'))

    except (json.JSONDecodeError, KeyError, IndexError, ValueError) as e:
        logging.debug(f"Error parsing snapshot time: {e}")
        return None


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
