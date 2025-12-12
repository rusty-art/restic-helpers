import pytest
import os
import sys
import shutil
import tempfile
import subprocess
from unittest.mock import MagicMock, patch

# Add parent directory to path so we can import restic_utils
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import restic_utils as utils

@pytest.fixture
def temp_repo():
    """Create a temporary directory for a Restic repository."""
    temp_dir = tempfile.mkdtemp(prefix="restic_test_repo_")
    repo_path = os.path.join(temp_dir, "repo")
    source_dir = os.path.join(temp_dir, "source")

    os.makedirs(repo_path)
    os.makedirs(source_dir)

    repo_config = {
        'name': 'test-repo',
        'repo': repo_path,
        'password': 'test-password',
        'sources': [source_dir]
    }

    yield {
        'dir': temp_dir,
        'repo_path': repo_path,
        'source_dir': source_dir,
        'config': repo_config
    }

    # Cleanup
    shutil.rmtree(temp_dir, ignore_errors=True)

@pytest.fixture(autouse=True)
def mock_subprocess(monkeypatch):
    """Mock subprocess.run to prevent accidental system changes (Task Scheduler, Toasts)."""
    original_run = subprocess.run

    def side_effect(args, **kwargs):
        cmd = args if isinstance(args, list) else args.split()
        cmd_str = " ".join(cmd)

        # Block Task Scheduler commands
        if "schtasks" in cmd_str:
            print(f"MOCKED: {cmd_str}")
            return subprocess.CompletedProcess(args, 0, stdout="SUCCESS", stderr="")

        # Block PowerShell Toast Notifications
        if "powershell" in cmd_str and "ToastNotification" in cmd_str:
            print(f"MOCKED TOAST: {cmd_str}")
            return subprocess.CompletedProcess(args, 0, stdout="SUCCESS", stderr="")

        # Allow Restic commands (we want to test them against temp repos)
        if "restic" in cmd_str or cmd[0].endswith("restic.exe") or cmd[0] == "restic":
            return original_run(args, **kwargs)

        # Allow rclone commands for tool availability checks
        if "rclone" in cmd_str or cmd[0].endswith("rclone.exe") or cmd[0] == "rclone":
            return original_run(args, **kwargs)

        # Allow where/which commands for tool availability checks
        if cmd[0] in ("where", "which"):
            return original_run(args, **kwargs)

        return original_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", side_effect)
