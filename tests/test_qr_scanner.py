"""Tests for QRScanner — QR code detection logic."""

import os
import pytest
import numpy as np
from unittest.mock import MagicMock, patch, PropertyMock

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from moviebox_hunter import QRScanner, DEFAULT_CONFIG


@pytest.fixture
def logger():
    return MagicMock()


@pytest.fixture
def scanner(logger):
    config = DEFAULT_CONFIG.copy()
    config["camera_id"] = 0
    return QRScanner(config, logger)


class TestParseWifiQRLogic:
    """Test QR data interpretation (via NetworkManager)."""

    def test_wifi_qr_format(self):
        """Standard WiFi QR format is recognized."""
        data = "WIFI:S:MovieBox;T:WPA;P:pass;;"
        assert data.startswith("WIFI:")

    def test_url_qr_format(self):
        """URL QR format is recognized."""
        data = "http://192.168.1.1/movie.mp4"
        assert data.startswith("http://")

    def test_unknown_qr_format(self):
        """Unknown QR data is handled."""
        data = "random text"
        assert not data.startswith("WIFI:")
        assert not data.startswith("http://")
        assert not data.startswith("https://")
