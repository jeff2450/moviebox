"""Tests for StorageManager — file organization and duplicate detection."""

import json
import os
import pytest
import tempfile
import shutil
from unittest.mock import MagicMock

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from moviebox_hunter import StorageManager, DEFAULT_CONFIG


@pytest.fixture
def logger():
    return MagicMock()


@pytest.fixture
def temp_dir():
    d = tempfile.mkdtemp()
    yield d
    shutil.rmtree(d, ignore_errors=True)


class TestInitialize:
    def test_creates_directory(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = os.path.join(temp_dir, "downloads")
        sm = StorageManager(config, logger)
        result = sm.initialize()
        assert os.path.isdir(result)

    def test_returns_absolute_path(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = os.path.join(temp_dir, "downloads")
        sm = StorageManager(config, logger)
        result = sm.initialize()
        assert os.path.isabs(result)


class TestSessionDir:
    def test_creates_timestamped_directory(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        sm.initialize()
        session = sm.session_dir()
        assert os.path.isdir(session)
        assert "session_" in session

    def test_multiple_sessions_unique(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        sm.initialize()
        s1 = sm.session_dir()
        import time
        time.sleep(1.5)  # Need > 1s to change YYYYMMDD_HHMMSS timestamp
        s2 = sm.session_dir()
        assert s1 != s2


class TestHashFile:
    def test_hash_consistency(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        fpath = os.path.join(temp_dir, "test.txt")
        with open(fpath, "w") as f:
            f.write("hello world")
        h1 = sm._hash_file(fpath)
        h2 = sm._hash_file(fpath)
        assert h1 == h2
        assert h1 is not None

    def test_different_files_different_hashes(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        f1 = os.path.join(temp_dir, "a.txt")
        f2 = os.path.join(temp_dir, "b.txt")
        with open(f1, "w") as f:
            f.write("content A")
        with open(f2, "w") as f:
            f.write("content B")
        h1 = sm._hash_file(f1)
        h2 = sm._hash_file(f2)
        assert h1 != h2

    def test_missing_file_returns_none(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        result = sm._hash_file(os.path.join(temp_dir, "nonexistent"))
        assert result is None


class TestDuplicateDetection:
    def test_detects_duplicate(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        sm.initialize()
        fpath = os.path.join(temp_dir, "test.txt")
        with open(fpath, "w") as f:
            f.write("duplicate content")
        assert sm.is_duplicate(fpath) is False  # First time
        assert sm.is_duplicate(fpath) is True   # Second time


class TestWriteReport:
    def test_writes_valid_json(self, logger, temp_dir):
        config = DEFAULT_CONFIG.copy()
        config["download_dir"] = temp_dir
        sm = StorageManager(config, logger)
        sm.initialize()
        report = {"timestamp": "2024-01-01T00:00:00", "files": ["a.mp4"], "file_count": 1}
        path = sm.write_report(temp_dir, report)
        assert os.path.exists(path)
        with open(path) as f:
            loaded = json.load(f)
        assert loaded["file_count"] == 1
