"""Integration tests for MovieBoxHunter orchestrator."""

import os
import pytest
import tempfile
import shutil
from unittest.mock import MagicMock, patch

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from moviebox_hunter import MovieBoxHunter, DEFAULT_CONFIG, build_parser


class TestArgumentParser:
    def test_default_args(self):
        parser = build_parser()
        args = parser.parse_args([])
        assert args.camera == 0
        assert args.output == "./moviebox_captures"
        assert args.file is None
        assert args.no_resume is False
        assert args.workers == 3
        assert args.timeout == 120
        assert args.verbose is False

    def test_custom_camera(self):
        parser = build_parser()
        args = parser.parse_args(["--camera", "1"])
        assert args.camera == 1

    def test_custom_output(self):
        parser = build_parser()
        args = parser.parse_args(["-o", "/tmp/media"])
        assert args.output == "/tmp/media"

    def test_file_mode(self):
        parser = build_parser()
        args = parser.parse_args(["--file", "qr.png"])
        assert args.file == "qr.png"

    def test_verbose(self):
        parser = build_parser()
        args = parser.parse_args(["-v"])
        assert args.verbose is True

    def test_no_resume(self):
        parser = build_parser()
        args = parser.parse_args(["--no-resume"])
        assert args.no_resume is True


class TestMovieBoxHunterInit:
    def test_default_config(self):
        hunter = MovieBoxHunter()
        assert hunter.config["camera_id"] == 0
        assert hunter.config["download_dir"] == "./moviebox_captures"

    def test_custom_config(self):
        config = DEFAULT_CONFIG.copy()
        config["camera_id"] = 2
        config["download_dir"] = "/tmp/test"
        hunter = MovieBoxHunter(config)
        assert hunter.config["camera_id"] == 2
        assert hunter.config["download_dir"] == "/tmp/test"

    def test_components_initialized(self):
        hunter = MovieBoxHunter()
        assert hunter.storage is not None
        assert hunter.scanner is not None
        assert hunter.network is not None
        assert hunter.hunter is not None


class TestHandleQR:
    def test_processing_lock(self):
        hunter = MovieBoxHunter()
        hunter.is_processing = True
        hunter.storage.initialize()
        # Should not process when already processing
        hunter.handle_qr("WIFI:S:Test;T:WPA;P:pass;;")
        # No exception = pass

    def test_unknown_qr(self):
        hunter = MovieBoxHunter()
        hunter.storage.initialize()
        hunter.handle_qr("random text that is not a qr code")
        # Should log warning and not crash


class TestMovieBoxShareURL:
    def test_parse_moviebox_share_url_keeps_transfer_endpoint(self):
        hunter = MovieBoxHunter()
        share = hunter._parse_moviebox_share_url(
            "https://h5.aoneroom.com/download?type=/transfer/wifi_connect"
            "&mb_wifi_ssid=DIRECT-ZZ-MOVIEBOX-4RNS"
            "&mb_wifi_pwd=secret"
            "&mb_ip=192.168.49.1"
        )

        assert share is not None
        assert share["ssid"] == "DIRECT-ZZ-MOVIEBOX-4RNS"
        assert share["ip"] == "192.168.49.1"
        assert share["endpoint"] == "/transfer/wifi_connect"


class TestSensitiveLogging:
    """Verify that passwords are not logged in plain text."""

    def test_password_redaction(self):
        from moviebox_hunter import SensitiveFormatter
        import logging

        formatter = SensitiveFormatter("%(message)s")
        record = logging.LogRecord(
            "test", logging.INFO, "", 0,
            "Connecting with password: secret123", (), None
        )
        formatted = formatter.format(record)
        assert "secret123" not in formatted
        assert "REDACTED" in formatted

    def test_wifi_format_redaction(self):
        from moviebox_hunter import SensitiveFormatter
        import logging

        formatter = SensitiveFormatter("%(message)s")
        record = logging.LogRecord(
            "test", logging.INFO, "", 0,
            "WIFI:S:Net;T:WPA;P:password123;;", (), None
        )
        formatted = formatter.format(record)
        assert "password123" not in formatted
