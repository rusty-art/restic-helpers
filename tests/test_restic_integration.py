"""
Integration tests for restic-helpers scripts.

These tests require restic to be installed and available in PATH.
They create temporary repositories for testing backup/restore workflows.

NOTE: These tests do NOT modify any production data - all operations
are performed on temporary directories that are cleaned up after testing.
"""
import pytest
import os
import sys
import json
import subprocess
import tempfile
import shutil

# Add parent directory to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import restic_utils as utils

# Import scripts for testing
import importlib.util


def import_script(name):
    """Dynamically import a Python script as a module."""
    file_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        name
    )
    spec = importlib.util.spec_from_file_location("module.name", file_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Check if restic is available
def restic_available():
    """Check if restic is available in PATH."""
    try:
        result = subprocess.run(
            ['restic', 'version'],
            capture_output=True,
            text=True,
            timeout=5
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


# Skip all tests in this file if restic is not available
pytestmark = pytest.mark.skipif(
    not restic_available(),
    reason="restic not available in PATH"
)


@pytest.fixture
def temp_repo():
    """Create a temporary directory structure for testing."""
    temp_dir = tempfile.mkdtemp(prefix="restic_test_")
    repo_path = os.path.join(temp_dir, "repo")
    source_dir = os.path.join(temp_dir, "source")

    os.makedirs(repo_path)
    os.makedirs(source_dir)

    repo_config = {
        'name': 'test-repo',
        'repo': repo_path,
        'password': 'test-password-12345',
        'sources': [source_dir],
        'retention': {
            'keep-last': 5,
        }
    }

    yield {
        'dir': temp_dir,
        'repo_path': repo_path,
        'source_dir': source_dir,
        'config': repo_config
    }

    # Cleanup
    shutil.rmtree(temp_dir, ignore_errors=True)


class TestBackupLifecycle:
    """Test backup creation and management."""

    def test_repository_init(self, temp_repo):
        """Test repository initialization."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']

        # Repository should not exist initially
        exists, _ = runner.check_repo_exists(repo_config)
        assert exists is False

        # Initialize repository
        success, stdout, stderr, _ = runner.run(
            ["init"],
            repo_config=repo_config
        )
        assert success, f"Init failed: {stderr}"

        # Now it should exist
        exists, _ = runner.check_repo_exists(repo_config)
        assert exists is True

    def test_backup_and_find(self, temp_repo):
        """Test backup creation and file finding."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']
        source_dir = temp_repo['source_dir']

        # 1. Create a test file
        test_file = os.path.join(source_dir, "test_document.txt")
        with open(test_file, "w") as f:
            f.write("Hello Restic!")

        # 2. Initialize repository
        success, _, stderr, _ = runner.run(["init"], repo_config=repo_config)
        assert success, f"Init failed: {stderr}"

        # 3. Create backup
        success, _, stderr, _ = runner.run(
            ["backup", source_dir],
            repo_config=repo_config
        )
        assert success, f"Backup failed: {stderr}"

        # 4. Verify snapshot exists
        success, stdout, _, _ = runner.run(
            ["snapshots", "--json"],
            repo_config=repo_config
        )
        assert success
        snapshots = json.loads(stdout)
        assert len(snapshots) >= 1

        # 5. Find the file
        success, stdout, _, _ = runner.run(
            ["find", "--json", "test_document.txt"],
            repo_config=repo_config
        )
        assert success
        # restic find outputs JSON lines
        assert "test_document.txt" in stdout

    def test_incremental_backup(self, temp_repo):
        """Test incremental backup creates new snapshots."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']
        source_dir = temp_repo['source_dir']

        # Initialize
        runner.run(["init"], repo_config=repo_config)

        # Create first file and backup
        file1 = os.path.join(source_dir, "file1.txt")
        with open(file1, "w") as f:
            f.write("version 1")
        runner.run(["backup", source_dir], repo_config=repo_config)

        # Modify file and backup again
        with open(file1, "w") as f:
            f.write("version 2 - modified content")
        runner.run(["backup", source_dir], repo_config=repo_config)

        # Should have 2 snapshots
        success, stdout, _, _ = runner.run(
            ["snapshots", "--json"],
            repo_config=repo_config
        )
        assert success
        snapshots = json.loads(stdout)
        assert len(snapshots) == 2

    def test_retention_policy(self, temp_repo):
        """Test retention policy (forget)."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']
        source_dir = temp_repo['source_dir']

        # Initialize
        runner.run(["init"], repo_config=repo_config)

        # Create test file
        test_file = os.path.join(source_dir, "test.txt")
        with open(test_file, "w") as f:
            f.write("test")

        # Create multiple backups
        for i in range(3):
            with open(test_file, "w") as f:
                f.write(f"version {i}")
            runner.run(["backup", source_dir], repo_config=repo_config)

        # Apply retention policy (keep-last=2)
        success, _, stderr, _ = runner.run(
            ["forget", "--keep-last", "2", "--prune"],
            repo_config=repo_config
        )
        assert success, f"Forget failed: {stderr}"

        # Should have only 2 snapshots now
        success, stdout, _, _ = runner.run(
            ["snapshots", "--json"],
            repo_config=repo_config
        )
        assert success
        snapshots = json.loads(stdout)
        assert len(snapshots) == 2


class TestRestore:
    """Test file restoration."""

    def test_restore_file(self, temp_repo):
        """Test restoring a file from backup."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']
        source_dir = temp_repo['source_dir']
        temp_dir = temp_repo['dir']

        # Setup: create file and backup
        test_file = os.path.join(source_dir, "restore_test.txt")
        original_content = "Original content for restore test"
        with open(test_file, "w") as f:
            f.write(original_content)

        runner.run(["init"], repo_config=repo_config)
        runner.run(["backup", source_dir], repo_config=repo_config)

        # Get snapshot ID
        success, stdout, stderr, _ = runner.run(
            ["snapshots", "--json", "--latest", "1"],
            repo_config=repo_config
        )
        assert success, f"Failed to get snapshots: {stderr}"
        snapshots = json.loads(stdout) if stdout.strip() else []
        assert len(snapshots) > 0, f"No snapshots found. stdout={stdout}, stderr={stderr}"
        snapshot_id = snapshots[0]['short_id']

        # Create restore target
        restore_dir = os.path.join(temp_dir, "restored")
        os.makedirs(restore_dir)

        # Restore
        success, _, stderr, _ = runner.run(
            ["restore", snapshot_id, "--target", restore_dir],
            repo_config=repo_config
        )
        # On Windows, restic may fail to restore timestamps due to permission issues,
        # but the file contents are still restored correctly. We check the actual
        # restoration below, so we only fail here if NOT a timestamp error.
        if not success and sys.platform == "win32":
            # Allow timestamp errors on Windows
            if "timestamp" not in stderr.lower() and "access is denied" not in stderr.lower():
                assert success, f"Restore failed: {stderr}"
        elif not success:
            assert success, f"Restore failed: {stderr}"

        # Verify restored content
        # restic restores with full path structure
        restored_file = os.path.join(restore_dir, source_dir.lstrip('/').lstrip('C:/'), "restore_test.txt")
        # Handle Windows path structure
        if sys.platform == "win32":
            # On Windows, the path structure varies, search for the file
            for root, dirs, files in os.walk(restore_dir):
                if "restore_test.txt" in files:
                    restored_file = os.path.join(root, "restore_test.txt")
                    break

        assert os.path.exists(restored_file), f"Restored file not found. Restore dir contents: {os.listdir(restore_dir)}"
        with open(restored_file, "r") as f:
            assert f.read() == original_content


class TestExcludePatterns:
    """Test file exclusion patterns."""

    def test_exclude_pattern(self, temp_repo):
        """Test that exclude patterns work."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']
        source_dir = temp_repo['source_dir']

        # Create files
        include_file = os.path.join(source_dir, "important.txt")
        exclude_file = os.path.join(source_dir, "cache.tmp")
        with open(include_file, "w") as f:
            f.write("keep me")
        with open(exclude_file, "w") as f:
            f.write("exclude me")

        # Initialize and backup with exclude
        runner.run(["init"], repo_config=repo_config)
        runner.run(
            ["backup", source_dir, "--exclude", "*.tmp"],
            repo_config=repo_config
        )

        # Find should return important.txt but not cache.tmp
        success, stdout, _, _ = runner.run(
            ["find", "--json", "*.txt"],
            repo_config=repo_config
        )
        assert success
        assert "important.txt" in stdout

        success, stdout, _, _ = runner.run(
            ["find", "--json", "*.tmp"],
            repo_config=repo_config
        )
        assert success
        # Should not find the .tmp file
        assert "cache.tmp" not in stdout


class TestCheckRepository:
    """Test repository health checks."""

    def test_check_empty_repo(self, temp_repo):
        """Test checking an empty (but initialized) repository."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']

        # Initialize
        runner.run(["init"], repo_config=repo_config)

        # Check should pass
        success, _, stderr, _ = runner.run(
            ["check"],
            repo_config=repo_config
        )
        assert success, f"Check failed: {stderr}"

    def test_check_with_data(self, temp_repo):
        """Test checking a repository with data."""
        runner = utils.ResticRunner(skip_config=True)
        repo_config = temp_repo['config']
        source_dir = temp_repo['source_dir']

        # Create file and backup
        test_file = os.path.join(source_dir, "data.txt")
        with open(test_file, "w") as f:
            f.write("Some data to backup")

        runner.run(["init"], repo_config=repo_config)
        runner.run(["backup", source_dir], repo_config=repo_config)

        # Check should pass
        success, _, stderr, _ = runner.run(
            ["check"],
            repo_config=repo_config
        )
        assert success, f"Check failed: {stderr}"
