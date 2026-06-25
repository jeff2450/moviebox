"""Tests for FileHunter — HTTP discovery and download logic."""

import os
import pytest
import responses
from unittest.mock import MagicMock, patch, mock_open

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from moviebox_hunter import FileHunter, DEFAULT_CONFIG


@pytest.fixture
def logger():
    return MagicMock()


@pytest.fixture
def hunter(logger):
    return FileHunter(DEFAULT_CONFIG, logger)


class TestSanitizeIP:
    def test_valid_ips(self, hunter):
        assert hunter._sanitize_ip("192.168.1.1") == "192.168.1.1"
        assert hunter._sanitize_ip("10.0.0.1") == "10.0.0.1"
        assert hunter._sanitize_ip(" 192.168.1.1 ") == "192.168.1.1"

    def test_invalid_ips(self, hunter):
        assert hunter._sanitize_ip("999.999.999.999") is None
        assert hunter._sanitize_ip("abc.def.ghi.jkl") is None
        assert hunter._sanitize_ip("") is None
        assert hunter._sanitize_ip("192.168.1") is None

    def test_command_injection(self, hunter):
        assert hunter._sanitize_ip("192.168.1.1; cat /etc/passwd") is None


class TestDiscoverServer:
    @responses.activate
    def test_discovers_server_on_port_80(self, hunter, logger):
        responses.add(
            responses.GET, "http://192.168.43.1:80/",
            body="<html><a href='movie.mp4'>movie.mp4</a></html>",
            status=200,
            content_type="text/html",
        )
        result = hunter.discover_server("192.168.43.1")
        assert result is not None
        assert result["base_url"] == "http://192.168.43.1:80"

    @responses.activate
    def test_returns_none_when_no_server(self, hunter, logger):
        # No responses registered = all connections fail
        result = hunter.discover_server("192.168.43.1")
        assert result is None

    @responses.activate
    def test_discovers_video_stream(self, hunter, logger):
        responses.add(
            responses.GET, "http://192.168.43.1:80/",
            body="video data",
            status=200,
            content_type="video/mp4",
        )
        result = hunter.discover_server("192.168.43.1")
        assert result is not None
        assert result.get("direct_video_url") is not None

    @responses.activate
    def test_discovers_moviebox_transfer_endpoint(self, hunter, logger):
        responses.add(
            responses.GET, "http://192.168.43.1:8988/transfer/wifi_connect",
            json={"items": []},
            status=200,
        )
        result = hunter.discover_server("192.168.43.1", extra_endpoints=["/transfer/wifi_connect"])
        assert result is not None
        assert result["base_url"] == "http://192.168.43.1:8988"
        assert result["endpoint"] == "/transfer/wifi_connect"

    @responses.activate
    def test_discovers_plain_json_service(self, hunter, logger):
        responses.add(
            responses.GET, "http://192.168.43.1:80/api/files",
            json={"items": []},
            status=200,
        )
        result = hunter.discover_server("192.168.43.1")
        assert result is not None
        assert result["base_url"] == "http://192.168.43.1:80"

    @responses.activate
    def test_discovers_server_from_port_sweep(self, hunter, logger):
        responses.add(
            responses.GET, "http://192.168.43.1:45678/",
            body="<html><a href='movie.mp4'>movie.mp4</a></html>",
            status=200,
            content_type="text/html",
        )
        with patch.object(hunter, "_scan_open_ports", return_value=[45678]):
            result = hunter.discover_server_by_port_sweep("192.168.43.1")
        assert result is not None
        assert result["base_url"] == "http://192.168.43.1:45678"

    @responses.activate
    def test_invalid_ip_returns_none(self, hunter, logger):
        result = hunter.discover_server("not_an_ip")
        assert result is None

    def test_port_scan_list_includes_configured_ranges_and_common_ports(self, logger):
        config = DEFAULT_CONFIG.copy()
        config["port_scan_ranges"] = [[3, 5], [5, 4]]
        config["common_ports"] = [80, 5]
        hunter = FileHunter(config, logger)
        assert hunter._port_scan_list() == [3, 4, 5, 80]


class TestCrawlAndDownload:
    @responses.activate
    def test_downloads_found_media(self, hunter, logger, tmp_path):
        # Mock directory listing
        responses.add(
            responses.GET, "http://192.168.43.1:80/",
            body="<html><a href='movie.mp4'>movie.mp4</a></html>",
            status=200, content_type="text/html",
        )
        # Mock file download
        responses.add(
            responses.GET, "http://192.168.43.1:80/movie.mp4",
            body=b"fake video content" * 1000,
            status=200, content_type="video/mp4",
            headers={"content-length": str(len(b"fake video content" * 1000))},
        )

        server_info = {
            "base_url": "http://192.168.43.1:80",
            "direct_video_url": None,
            "endpoint": "/",
        }
        output = str(tmp_path)
        downloaded = hunter.crawl_and_download(server_info, output)
        assert len(downloaded) == 1
        assert os.path.exists(downloaded[0])

    @responses.activate
    def test_no_media_found(self, hunter, logger, tmp_path):
        responses.add(
            responses.GET, "http://192.168.43.1:80/",
            body="<html><h1>Empty</h1></html>",
            status=200, content_type="text/html",
        )

        server_info = {
            "base_url": "http://192.168.43.1:80",
            "direct_video_url": None,
            "endpoint": "/",
        }
        output = str(tmp_path)
        downloaded = hunter.crawl_and_download(server_info, output)
        assert downloaded == []


class TestDownloadFile:
    @responses.activate
    def test_downloads_file(self, hunter, tmp_path):
        content = b"fake video content" * 100
        responses.add(
            responses.GET, "http://192.168.43.1:80/movie.mp4",
            body=content,
            status=200, content_type="video/mp4",
            headers={"content-length": str(len(content))},
        )
        output = str(tmp_path)
        result = hunter._download_file("http://192.168.43.1:80/movie.mp4", output)
        assert result is not None
        assert os.path.exists(result)
        with open(result, "rb") as f:
            assert f.read() == content

    @responses.activate
    def test_handles_download_failure(self, hunter, tmp_path):
        responses.add(
            responses.GET, "http://192.168.43.1:80/bad.mp4",
            body=Exception("Connection refused"),
        )
        output = str(tmp_path)
        result = hunter._download_file("http://192.168.43.1:80/bad.mp4", output)
        assert result is None

    @responses.activate
    def test_url_encoded_filename(self, hunter, tmp_path):
        responses.add(
            responses.GET, "http://192.168.43.1:80/my%20movie.mp4",
            body=b"content",
            status=200, content_type="video/mp4",
            headers={"content-length": "7"},
        )
        output = str(tmp_path)
        result = hunter._download_file("http://192.168.43.1:80/my%20movie.mp4", output)
        assert result is not None
        assert "my movie.mp4" in result
