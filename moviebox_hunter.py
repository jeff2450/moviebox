#!/usr/bin/env python3
"""
MovieBox QR Hunter.

Scans MovieBox/WiFi/direct URL QR codes, connects to local hotspots when
possible, discovers HTTP media servers, and downloads available media.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import cv2
import netifaces
import requests

try:
    from pyzbar.pyzbar import ZBarSymbol
    from pyzbar.pyzbar import decode as pyzbar_decode
except Exception:  # pragma: no cover - depends on native zbar install
    ZBarSymbol = None
    pyzbar_decode = None


DEFAULT_CONFIG: dict[str, Any] = {
    "camera_id": 0,
    "camera_width": 640,
    "camera_height": 480,
    "camera_fps": 30,
    "detect_every_frames": 1,
    "pyzbar_every_frames": 5,
    "server_probe_timeout": 2,
    "port_scan_timeout": 0.25,
    "port_scan_workers": 256,
    "port_scan_ranges": [
        [1, 1024],
        [3000, 10000],
        [12000, 13000],
        [19000, 20000],
        [23000, 24000],
        [34000, 35000],
        [39000, 40000],
        [45000, 46000],
        [49000, 50100],
    ],
    "download_timeout": 120,
    "download_dir": "./moviebox_captures",
    "common_ports": [80, 8080, 8000, 8888, 8988, 8999, 9000, 3000, 5000, 7000, 7070, 9999],
    "probe_endpoints": [
        "/",
        "/files",
        "/download",
        "/downloads",
        "/transfer/wifi_connect",
        "/wifi_connect",
        "/transfer",
        "/api/files",
        "/api/file/list",
        "/api/media",
        "/share",
        "/list",
        "/video",
        "/movies",
        "/media",
        "/storage",
        "/gallery",
        "/DCIM",
    ],
    "media_extensions": [
        ".mp4",
        ".mkv",
        ".avi",
        ".mov",
        ".wmv",
        ".flv",
        ".webm",
        ".m4v",
        ".mp3",
        ".aac",
        ".wav",
        ".m3u8",
    ],
    "common_names": [
        "movie.mp4",
        "movie.mkv",
        "video.mp4",
        "video.mkv",
        "film.mp4",
        "media.mp4",
        "output.mp4",
        "share.mp4",
        "Movie.mp4",
        "Movie.mkv",
        "VIDEO.mp4",
        "VID_001.mp4",
        "clip.mp4",
        "record.mp4",
        "capture.mp4",
        "stream.mp4",
    ],
    "log_file": "moviebox_hunter.log",
    "processed_qr_db": "processed_qrs.json",
    "workers": 3,
    "resume": True,
    "verbose": False,
}

CONFIG = DEFAULT_CONFIG

MEDIA_CONTENT_TYPES = ("video/", "audio/", "application/octet-stream", "application/vnd.apple.mpegurl")


def is_android_runtime() -> bool:
    """Detect Android/Termux, where sys.platform usually still reports linux."""
    return (
        hasattr(sys, "getandroidapilevel")
        or bool(os.environ.get("ANDROID_ROOT") and os.environ.get("ANDROID_DATA"))
        or "com.termux" in os.environ.get("PREFIX", "")
    )


class SensitiveFormatter(logging.Formatter):
    """Logging formatter that redacts WiFi passwords and password-like fields."""

    WIFI_PATTERN = re.compile(r"(WIFI:[^;\n]*;[^;\n]*;P:)([^;\n]*)(;)", re.IGNORECASE)
    PASSWORD_PATTERN = re.compile(r"(?i)(password\s*[:=]\s*)([^\s,;]+)")
    XML_KEY_PATTERN = re.compile(r"(?i)(keyMaterial>)([^<]+)(</keyMaterial>)")

    @classmethod
    def redact(cls, text: str) -> str:
        text = cls.WIFI_PATTERN.sub(r"\1REDACTED\3", text)
        text = cls.PASSWORD_PATTERN.sub(r"\1REDACTED", text)
        text = cls.XML_KEY_PATTERN.sub(r"\1REDACTED\3", text)
        text = re.sub(r"(?i)(mb_wifi_pwd=)[^&\s]+", r"\1REDACTED", text)
        return text

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return self.redact(text)


class Logger:
    def __init__(self, log_path: str | None = None, verbose: bool = False):
        self.log_path = log_path
        self._logger = logging.getLogger(f"moviebox_hunter.{id(self)}")
        self._logger.setLevel(logging.DEBUG if verbose else logging.INFO)
        self._logger.propagate = False

        formatter = SensitiveFormatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

        stream = logging.StreamHandler()
        stream.setLevel(logging.DEBUG if verbose else logging.INFO)
        stream.setFormatter(formatter)
        self._logger.addHandler(stream)

        if log_path:
            file_handler = logging.FileHandler(log_path, encoding="utf-8")
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(formatter)
            self._logger.addHandler(file_handler)

    def debug(self, msg: str) -> None:
        self._logger.debug(msg)

    def info(self, msg: str) -> None:
        self._logger.info(msg)

    def warn(self, msg: str) -> None:
        self._logger.warning(msg)

    def error(self, msg: str) -> None:
        self._logger.error(msg)

    def success(self, msg: str) -> None:
        self._logger.info(f"SUCCESS: {msg}")


class QRHistory:
    """Persistent QR deduplication by QR content hash."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.hashes: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.db_path):
            return
        try:
            with open(self.db_path, encoding="utf-8") as f:
                data = json.load(f)
            self.hashes = set(data.get("hashes", []))
        except (json.JSONDecodeError, OSError):
            self.hashes = set()

    def _save(self) -> None:
        try:
            with open(self.db_path, "w", encoding="utf-8") as f:
                json.dump({"hashes": sorted(self.hashes)}, f, indent=2)
        except OSError:
            pass

    @staticmethod
    def _hash(data: str) -> str:
        return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]

    def is_processed(self, qr_data: str) -> bool:
        return self._hash(qr_data) in self.hashes

    def mark_processed(self, qr_data: str) -> None:
        self.hashes.add(self._hash(qr_data))
        self._save()


class StorageManager:
    def __init__(self, config: dict[str, Any], logger: Logger):
        self.config = config
        self.logger = logger
        self.base_dir = Path(config["download_dir"])
        self.session_count = 0
        self._seen_hashes: set[str] = set()

    def initialize(self) -> str:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        resolved = str(self.base_dir.resolve())
        self.logger.info(f"Storage initialized at {resolved}")
        return resolved

    def session_dir(self) -> str:
        self.session_count += 1
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.base_dir / f"session_{ts}_{self.session_count}"
        path.mkdir(parents=True, exist_ok=True)
        return str(path.resolve())

    def _hash_file(self, filepath: str) -> str | None:
        try:
            h = hashlib.sha256()
            with open(filepath, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            return h.hexdigest()
        except OSError:
            return None

    def is_duplicate(self, filepath: str) -> bool:
        digest = self._hash_file(filepath)
        if not digest:
            return False
        if digest in self._seen_hashes:
            return True
        self._seen_hashes.add(digest)
        return False

    def write_report(self, output_dir: str, report: dict[str, Any]) -> str:
        path = os.path.join(output_dir, "report.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        self.logger.info(f"Report saved: {path}")
        return path


class QRScanner:
    def __init__(self, config: dict[str, Any], logger: Logger):
        self.config = config
        self.logger = logger
        self.camera = None
        self.running = False
        self.qr_detector = cv2.QRCodeDetector()

    def initialize(self) -> bool:
        tried: list[int] = []
        for cam_id in [self.config["camera_id"], 0, 1]:
            if cam_id in tried:
                continue
            tried.append(cam_id)
            backend = cv2.CAP_DSHOW if sys.platform == "win32" else 0
            self.camera = cv2.VideoCapture(cam_id, backend) if backend else cv2.VideoCapture(cam_id)
            if not self.camera.isOpened():
                self.camera.release()
                continue

            time.sleep(0.8)
            self.camera.set(cv2.CAP_PROP_FRAME_WIDTH, int(self.config.get("camera_width", 640)))
            self.camera.set(cv2.CAP_PROP_FRAME_HEIGHT, int(self.config.get("camera_height", 480)))
            self.camera.set(cv2.CAP_PROP_FPS, int(self.config.get("camera_fps", 30)))
            self.camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if sys.platform == "win32":
                self.camera.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))

            for attempt in range(10):
                ret, frame = self.camera.read()
                if ret and frame is not None:
                    self.logger.info(f"Camera initialized (ID: {cam_id}, attempt {attempt + 1})")
                    return True
                time.sleep(0.2)
            self.camera.release()

        self.logger.error("Cannot open any camera.")
        return False

    def decode_image(self, image_path: str) -> list[str]:
        frame = cv2.imread(image_path)
        if frame is None:
            raise FileNotFoundError(f"Could not read image: {image_path}")
        return self._decode_frame(frame, use_pyzbar=True)

    def _decode_frame(self, frame: Any, use_pyzbar: bool = False) -> list[str]:
        results: list[str] = []
        try:
            retval, decoded_info, _points, _ = self.qr_detector.detectAndDecodeMulti(frame)
            if retval:
                results.extend(info.strip() for info in decoded_info if info and info.strip())
        except Exception:
            pass

        if use_pyzbar and pyzbar_decode:
            try:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                symbols = [ZBarSymbol.QRCODE] if ZBarSymbol else None
                for barcode in pyzbar_decode(gray, symbols=symbols):
                    data = barcode.data.decode("utf-8", errors="replace").strip()
                    if data:
                        results.append(data)
            except Exception as e:
                self.logger.debug(f"pyzbar decode failed: {e}")

        return list(dict.fromkeys(results))

    def scan_forever(self, on_qr_callback: Any) -> None:
        if is_android_runtime() and shutil.which("termux-camera-photo"):
            self._scan_termux_camera_forever(on_qr_callback)
            return

        if not self.initialize():
            if is_android_runtime():
                self.logger.error(
                    "Android camera mode needs Termux:API. Install the Termux:API app and package, "
                    "or scan a saved image with --file."
                )
            return

        self.running = True
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER - RUNNING")
        self.logger.info("Hold QR code steady in the camera view")
        self.logger.info("Press 'q' in the camera window to quit")
        self.logger.info("=" * 50)

        last_detected = ""
        cooldown_until = 0.0
        frame_count = 0
        detection_thread: threading.Thread | None = None
        detect_every = max(1, int(self.config.get("detect_every_frames", 1)))
        pyzbar_every = max(1, int(self.config.get("pyzbar_every_frames", 5)))

        def detect_qr_thread(frame: Any, use_pyzbar: bool) -> None:
            nonlocal last_detected, cooldown_until
            if time.time() < cooldown_until:
                return
            for qr_data in self._decode_frame(frame, use_pyzbar=use_pyzbar):
                if qr_data == last_detected:
                    continue
                last_detected = qr_data
                cooldown_until = time.time() + 3
                self.logger.info(f"QR detected: {qr_data[:80]}")
                threading.Thread(target=on_qr_callback, args=(qr_data,), daemon=True).start()
                return

        while self.running:
            ret, frame = self.camera.read()
            if not ret:
                self.logger.warn("Camera read failed; retrying...")
                time.sleep(0.1)
                continue

            frame_count += 1
            h, w = frame.shape[:2]
            cx, cy = w // 2, h // 2
            box_size = min(w, h) // 2
            cv2.rectangle(
                frame,
                (cx - box_size // 2, cy - box_size // 2),
                (cx + box_size // 2, cy + box_size // 2),
                (0, 255, 0),
                2,
            )
            cv2.putText(
                frame,
                "Align QR code here - q to quit",
                (10, h - 15),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 255, 0),
                2,
            )

            if frame_count % detect_every == 0:
                detector_busy = detection_thread is not None and detection_thread.is_alive()
                if not detector_busy:
                    detection_thread = threading.Thread(
                        target=detect_qr_thread,
                        args=(frame.copy(), frame_count % pyzbar_every == 0),
                        daemon=True,
                    )
                    detection_thread.start()

            cv2.imshow("MovieBox QR Hunter", frame)
            if cv2.waitKey(1) & 0xFF == ord("q"):
                self.running = False

        if detection_thread and detection_thread.is_alive():
            detection_thread.join(timeout=1)
        self.camera.release()
        cv2.destroyAllWindows()

    def _scan_termux_camera_forever(self, on_qr_callback: Any) -> None:
        self.running = True
        temp_dir = tempfile.mkdtemp(prefix="moviebox_camera_")
        image_path = os.path.join(temp_dir, "capture.jpg")
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER - ANDROID CAMERA")
        self.logger.info("Camera capture provided by termux-camera-photo")
        self.logger.info("Press Ctrl+C to quit")
        self.logger.info("=" * 50)
        try:
            while self.running:
                result = subprocess.run(
                    ["termux-camera-photo", "-c", str(self.config["camera_id"]), image_path],
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
                if result.returncode != 0:
                    self.logger.warn("termux-camera-photo failed; check Android camera permission")
                    time.sleep(2)
                    continue

                for qr_data in self.decode_image(image_path):
                    self.logger.success(f"QR detected: {qr_data[:80]}...")
                    on_qr_callback(qr_data)
                time.sleep(0.7)
        except KeyboardInterrupt:
            self.running = False
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class NetworkManager:
    def __init__(self, config: dict[str, Any], logger: Logger):
        self.config = config
        self.logger = logger
        self.platform = "Android" if is_android_runtime() else platform.system()

    def _sanitize_input(self, value: str) -> str:
        return re.sub(r"[;&|`$<>]", "", value or "").strip()

    def parse_wifi_qr(self, qr_data: str) -> dict[str, str]:
        fields = self._split_wifi_fields(qr_data[5:] if qr_data.startswith("WIFI:") else qr_data)
        security = fields.get("T", "WPA")
        return {
            "ssid": fields.get("S", ""),
            "password": fields.get("P", ""),
            "type": security,
            "security": security,
        }

    def _split_wifi_fields(self, payload: str) -> dict[str, str]:
        fields: dict[str, str] = {}
        current = []
        parts = []
        escaped = False
        for char in payload:
            if escaped:
                current.append(char)
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == ";":
                parts.append("".join(current))
                current = []
            else:
                current.append(char)
        if current:
            parts.append("".join(current))

        for part in parts:
            if ":" not in part:
                continue
            key, value = part.split(":", 1)
            fields[key.upper()] = value
        return fields

    def parse_direct_qr(self, qr_data: str) -> dict[str, Any]:
        parts = qr_data.replace("DIRECT:", "", 1).split(":")
        port = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 80
        return {
            "ip": parts[0] if parts else "",
            "port": port,
            "key": parts[2] if len(parts) > 2 else "",
        }

    def connect_to_hotspot(self, network: dict[str, str]) -> str | None:
        ssid = network.get("ssid", "")
        password = network.get("password", "")
        security = (network.get("security") or network.get("type") or "WPA").lower()

        if not ssid:
            self.logger.error("No SSID found in QR data.")
            return None

        self.logger.info(f"Attempting auto-connect to SSID: {ssid}")

        if is_android_runtime():
            return self._connect_android(ssid)
        if sys.platform == "win32":
            return self._connect_windows(ssid, password, security)
        if sys.platform == "linux":
            return self._connect_linux(ssid, password, security)
        if sys.platform == "darwin":
            return self._connect_macos(ssid, password)

        self.logger.warn(f"Unsupported platform: {sys.platform}")
        input(f"Connect to '{ssid}' manually, then press ENTER...")
        return self._find_gateway()

    def _connect_android(self, ssid: str) -> str | None:
        self.logger.warn("Android does not allow this CLI to join WiFi networks directly.")
        if shutil.which("am"):
            subprocess.run(["am", "start", "-a", "android.settings.WIFI_SETTINGS"], capture_output=True, timeout=10)
        if shutil.which("termux-wifi-connectioninfo"):
            try:
                result = subprocess.run(
                    ["termux-wifi-connectioninfo"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if result.returncode == 0:
                    info = json.loads(result.stdout or "{}")
                    current_ssid = str(info.get("ssid", "")).strip('"')
                    if current_ssid == ssid:
                        self.logger.success(f"Already connected to {ssid}")
                        return self._find_gateway()
            except (json.JSONDecodeError, subprocess.SubprocessError, OSError):
                pass

        input(f"Connect to '{ssid}' in Android WiFi settings, then press ENTER...")
        return self._find_gateway()

    def _connect_windows(self, ssid: str, password: str, security: str = "wpa") -> str | None:
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", ssid)[:80] or "moviebox"
        profile_path = os.path.join(tempfile.gettempdir(), f"{safe_name}_profile.xml")
        auth = "open" if security == "nopass" else "WPA2PSK"
        encryption = "none" if security == "nopass" else "AES"
        key_xml = ""
        if security != "nopass":
            key_xml = f"""
            <sharedKey>
                <keyType>passPhrase</keyType>
                <protected>false</protected>
                <keyMaterial>{html.escape(password)}</keyMaterial>
            </sharedKey>"""
        profile_xml = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
    <name>{html.escape(ssid)}</name>
    <SSIDConfig><SSID><name>{html.escape(ssid)}</name></SSID></SSIDConfig>
    <connectionType>ESS</connectionType>
    <connectionMode>auto</connectionMode>
    <MSM>
        <security>
            <authEncryption>
                <authentication>{auth}</authentication>
                <encryption>{encryption}</encryption>
                <useOneX>false</useOneX>
            </authEncryption>{key_xml}
        </security>
    </MSM>
</WLANProfile>"""
        try:
            with open(profile_path, "w", encoding="utf-8") as f:
                f.write(profile_xml)
            add_result = subprocess.run(
                ["netsh", "wlan", "add", "profile", f"filename={profile_path}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            if add_result.stdout.strip():
                self.logger.debug(add_result.stdout.strip())

            command = ["netsh", "wlan", "connect", f"name={ssid}", f"ssid={ssid}"]
            interface = self._windows_wifi_interface()
            if interface:
                command.append(f"interface={interface}")
            connect_result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            if connect_result.stdout.strip():
                self.logger.debug(connect_result.stdout.strip())

            if not self._wait_for_windows_ssid(ssid, timeout=25):
                self.logger.error(f"Windows did not switch to SSID '{ssid}'.")
                return None

            self.logger.success(f"Connected to {ssid}")
            time.sleep(5)
            return self._find_gateway()
        except subprocess.CalledProcessError as e:
            self.logger.error(f"netsh failed: {e}")
            output = "\n".join(part.strip() for part in [e.stdout, e.stderr] if part and part.strip())
            if output:
                self.logger.error(SensitiveFormatter.redact(output))
            visible = self._windows_visible_ssids()
            if visible and ssid not in visible:
                self.logger.error(f"SSID '{ssid}' is not visible to Windows right now.")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            current = self._windows_current_ssid()
            if current != ssid:
                self.logger.error(f"Still connected to '{current or 'unknown'}', not '{ssid}'.")
                return None
            return self._find_gateway()
        except FileNotFoundError as e:
            self.logger.error(f"netsh failed: {e}")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            current = self._windows_current_ssid()
            if current != ssid:
                self.logger.error(f"Still connected to '{current or 'unknown'}', not '{ssid}'.")
                return None
            return self._find_gateway()
        finally:
            try:
                os.remove(profile_path)
            except OSError:
                pass

    def _windows_wifi_interface(self) -> str | None:
        try:
            result = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            return None
        for line in result.stdout.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("name") and ":" in stripped:
                return stripped.split(":", 1)[1].strip()
        return None

    def _windows_current_ssid(self) -> str | None:
        try:
            result = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            return None
        for line in result.stdout.splitlines():
            stripped = line.strip()
            lower = stripped.lower()
            if lower.startswith("ssid") and "bssid" not in lower and ":" in stripped:
                return stripped.split(":", 1)[1].strip()
        return None

    def _wait_for_windows_ssid(self, ssid: str, timeout: int = 25) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._windows_current_ssid() == ssid:
                return True
            time.sleep(1)
        current = self._windows_current_ssid()
        self.logger.warn(f"Current WiFi SSID is '{current or 'unknown'}'.")
        return False

    def _windows_visible_ssids(self) -> set[str]:
        try:
            result = subprocess.run(
                ["netsh", "wlan", "show", "networks"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception:
            return set()
        ssids = set()
        for line in result.stdout.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("ssid") and ":" in stripped:
                value = stripped.split(":", 1)[1].strip()
                if value:
                    ssids.add(value)
        return ssids

    def _connect_linux(self, ssid: str, password: str, security: str = "wpa") -> str | None:
        command = ["nmcli", "device", "wifi", "connect", ssid]
        if security != "nopass" and password:
            command.extend(["password", password])
        try:
            subprocess.run(command, capture_output=True, timeout=30, check=True)
            self.logger.success(f"Connected to {ssid}")
            time.sleep(5)
            return self._find_gateway()
        except (subprocess.CalledProcessError, FileNotFoundError):
            self.logger.warn("nmcli failed; try manual connect")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            return self._find_gateway()

    def _connect_macos(self, ssid: str, password: str) -> str | None:
        try:
            subprocess.run(["networksetup", "-setairportnetwork", "en0", ssid, password], capture_output=True, timeout=30, check=True)
            self.logger.success(f"Connected to {ssid}")
            time.sleep(5)
            return self._find_gateway()
        except (subprocess.CalledProcessError, FileNotFoundError):
            self.logger.warn("networksetup failed; try manual connect")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            return self._find_gateway()

    def _find_gateway(self) -> str | None:
        try:
            gateways = netifaces.gateways()
            default = gateways.get("default", {})
            for _family, addr in default.items():
                if addr:
                    gateway = addr[0]
                    self.logger.info(f"Gateway detected: {gateway}")
                    return gateway
        except Exception as e:
            self.logger.error(f"Could not find gateway: {e}")
        gateway = self._find_gateway_from_proc_route()
        if gateway:
            self.logger.info(f"Gateway detected: {gateway}")
            return gateway
        return None

    def _find_gateway_from_proc_route(self) -> str | None:
        try:
            with open("/proc/net/route", encoding="utf-8") as routes:
                for line in routes.readlines()[1:]:
                    fields = line.strip().split()
                    if len(fields) < 3 or fields[1] != "00000000":
                        continue
                    raw_gateway = fields[2]
                    octets = [str(int(raw_gateway[i : i + 2], 16)) for i in range(6, -1, -2)]
                    return ".".join(octets)
        except OSError:
            return None
        return None

    def _ping(self, ip: str) -> bool:
        if sys.platform == "win32":
            command = ["ping", "-n", "1", "-w", "1000", ip]
        else:
            command = ["ping", "-c", "1", "-W", "1", ip]
        try:
            return subprocess.run(command, capture_output=True, timeout=3).returncode == 0
        except Exception:
            return False

    def disconnect(self) -> None:
        if is_android_runtime():
            return
        if sys.platform == "linux":
            try:
                subprocess.run(["nmcli", "device", "disconnect", "wlan0"], capture_output=True, timeout=10)
            except Exception:
                pass


class FileHunter:
    def __init__(self, config: dict[str, Any], logger: Logger):
        self.config = config
        self.logger = logger
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "MovieBoxHunter/1.0"})
        self.found_files: list[str] = []

    def _sanitize_ip(self, value: str) -> str | None:
        try:
            ip = str(ipaddress.ip_address((value or "").strip()))
            return ip if "." in ip else None
        except ValueError:
            return None

    def discover_server(
        self,
        gateway: str,
        extra_endpoints: list[str] | None = None,
        extra_ports: list[int] | None = None,
    ) -> dict[str, Any] | None:
        base_ip = self._sanitize_ip(gateway)
        if not base_ip:
            self.logger.error(f"Invalid gateway IP: {gateway}")
            return None

        self.logger.info(f"Scanning for HTTP server at {base_ip}...")
        ports = list(dict.fromkeys([int(port) for port in (extra_ports or [])] + [int(port) for port in self.config["common_ports"]]))
        endpoints = list(dict.fromkeys((extra_endpoints or []) + list(self.config["probe_endpoints"])))
        candidates: list[tuple[int, int, int, str, dict[str, Any]]] = []

        def probe(port_index: int, port: int, endpoint_index: int, endpoint: str) -> tuple[int, int, int, str, dict[str, Any]] | None:
            base_url = f"http://{base_ip}:{port}"
            url = urljoin(base_url + "/", endpoint.lstrip("/"))
            try:
                r = self.session.get(url, timeout=self.config["server_probe_timeout"])
            except requests.RequestException:
                return None

            content_type = r.headers.get("Content-Type", "").lower()
            server_info = {"base_url": base_url, "port": port, "endpoint": endpoint, "direct_video_url": None}
            if r.status_code < 500 and any(kind in content_type for kind in MEDIA_CONTENT_TYPES):
                server_info["direct_video_url"] = url
                return (3, port_index, endpoint_index, f"direct media at {url}", server_info)

            if r.status_code >= 500:
                return None

            body_preview = r.text[:1000].lower()
            keywords = ["video", "movie", "file", "download", "media", "mp4", "mkv", "list", "index", "storage"]
            if any(k in body_preview for k in keywords):
                return (2, port_index, endpoint_index, f"server at {url} (HTTP {r.status_code})", server_info)

            if 200 <= r.status_code < 400 and ("html" in content_type or "json" in content_type or "text/" in content_type):
                return (1, port_index, endpoint_index, f"HTTP service at {url} (HTTP {r.status_code})", server_info)

            return None

        max_workers = min(16, max(1, len(ports) * min(3, len(endpoints))))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(probe, port_index, port, endpoint_index, endpoint)
                for port_index, port in enumerate(ports)
                for endpoint_index, endpoint in enumerate(endpoints)
            ]
            for future in as_completed(futures):
                result = future.result()
                if result:
                    candidates.append(result)

        if candidates:
            score, _port_index, _endpoint_index, message, server_info = sorted(
                candidates,
                key=lambda item: (-item[0], item[1], item[2]),
            )[0]
            if score == 3:
                self.logger.success(f"Found {message}")
            else:
                self.logger.success(f"Found {message}")
            return server_info

        self.logger.warn(f"No MovieBox server found at {base_ip}")
        return None

    def discover_server_by_port_sweep(
        self,
        gateway: str,
        extra_endpoints: list[str] | None = None,
    ) -> dict[str, Any] | None:
        base_ip = self._sanitize_ip(gateway)
        if not base_ip:
            self.logger.error(f"Invalid gateway IP: {gateway}")
            return None

        self.logger.info(f"Sweeping TCP ports on {base_ip} for hidden MovieBox service...")
        open_ports = self._scan_open_ports(base_ip)
        if not open_ports:
            self.logger.warn(f"No open TCP ports found on {base_ip} in configured scan ranges.")
            return None

        preview = ", ".join(str(port) for port in open_ports[:30])
        suffix = "..." if len(open_ports) > 30 else ""
        self.logger.info(f"Open TCP port(s) on {base_ip}: {preview}{suffix}")
        return self.discover_server(base_ip, extra_endpoints=extra_endpoints, extra_ports=open_ports)

    def _scan_open_ports(self, ip: str) -> list[int]:
        ports = self._port_scan_list()
        timeout = float(self.config.get("port_scan_timeout", 0.25))
        workers = min(max(1, int(self.config.get("port_scan_workers", 256))), len(ports))
        open_ports: list[int] = []

        def is_open(port: int) -> int | None:
            try:
                with socket.create_connection((ip, port), timeout=timeout):
                    return port
            except OSError:
                return None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(is_open, port) for port in ports]
            for future in as_completed(futures):
                port = future.result()
                if port is not None:
                    open_ports.append(port)

        return sorted(open_ports)

    def _port_scan_list(self) -> list[int]:
        ports: list[int] = []
        for item in self.config.get("port_scan_ranges", []):
            try:
                start, end = int(item[0]), int(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if start > end:
                start, end = end, start
            start = max(1, start)
            end = min(65535, end)
            ports.extend(range(start, end + 1))
        ports.extend(int(port) for port in self.config["common_ports"])
        return list(dict.fromkeys(ports))

    def crawl_and_download(self, server_info: dict[str, Any], output_dir: str) -> list[str]:
        base_url = server_info["base_url"]
        media_urls: list[str] = []

        if server_info.get("direct_video_url"):
            media_urls.append(server_info["direct_video_url"])

        self.logger.info(f"Crawling {base_url} for media files...")
        for endpoint in self.config["probe_endpoints"]:
            url = urljoin(base_url + "/", endpoint.lstrip("/"))
            try:
                r = self.session.get(url, timeout=self.config["server_probe_timeout"])
            except requests.RequestException:
                continue
            if r.status_code != 200:
                continue

            content_type = r.headers.get("Content-Type", "").lower()
            if any(kind in content_type for kind in MEDIA_CONTENT_TYPES):
                media_urls.append(url)
            elif "application/json" in content_type:
                media_urls.extend(self._extract_json_urls(r, base_url))
            else:
                media_urls.extend(self._extract_html_urls(r.text, base_url))

        media_urls.extend(self._bruteforce_common_names(base_url))
        media_urls = list(dict.fromkeys(url for url in media_urls if self._looks_like_media_url(url)))

        if not media_urls:
            self.logger.warn("No media files found on server.")
            return []

        self.logger.info(f"Downloading {len(media_urls)} file(s)...")
        workers = max(1, int(self.config.get("workers", 1)))
        downloaded: list[str] = []
        if workers == 1 or len(media_urls) == 1:
            for url in media_urls:
                path = self._download_file(url, output_dir)
                if path:
                    downloaded.append(path)
            return downloaded

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._download_file, url, output_dir) for url in media_urls]
            for future in as_completed(futures):
                path = future.result()
                if path:
                    downloaded.append(path)
        return downloaded

    def _extract_json_urls(self, response: requests.Response, base_url: str) -> list[str]:
        try:
            data = response.json()
        except json.JSONDecodeError:
            return []
        found: list[str] = []

        def walk(value: Any) -> None:
            if isinstance(value, str):
                if self._looks_like_media_url(value):
                    found.append(urljoin(base_url + "/", value))
            elif isinstance(value, dict):
                for key in ["url", "path", "file", "name", "filename", "downloadUrl", "href"]:
                    if key in value and isinstance(value[key], str):
                        found.append(urljoin(base_url + "/", value[key]))
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(data)
        return found

    def _extract_html_urls(self, body: str, base_url: str) -> list[str]:
        links = re.findall(r"""(?:href|src)=["']([^"']+)["']""", body, flags=re.IGNORECASE)
        return [urljoin(base_url + "/", link) for link in links if self._looks_like_media_url(link)]

    def _bruteforce_common_names(self, base_url: str) -> list[str]:
        found = []
        for name in self.config["common_names"]:
            url = urljoin(base_url + "/", name)
            try:
                r = self.session.head(url, timeout=2, allow_redirects=True)
            except requests.RequestException:
                continue
            if r.status_code == 200:
                content_type = r.headers.get("Content-Type", "").lower()
                if any(kind in content_type for kind in MEDIA_CONTENT_TYPES):
                    found.append(url)
                    self.logger.success(f"Found via common filename: {name}")
        return found

    def _looks_like_media_url(self, url: str) -> bool:
        lowered = unquote(urlparse(url).path).lower()
        return any(lowered.endswith(ext) for ext in self.config["media_extensions"])

    def _safe_filename(self, url: str) -> str:
        parsed = urlparse(url)
        filename = unquote(os.path.basename(parsed.path))
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename).strip(" .")
        if not filename or "." not in filename:
            filename = f"movie_{int(time.time())}.mp4"
        return filename

    def _download_file(self, url: str, output_dir: str) -> str | None:
        os.makedirs(output_dir, exist_ok=True)
        filename = self._safe_filename(url)
        filepath = os.path.join(output_dir, filename)

        counter = 1
        stem, ext = os.path.splitext(filename)
        while os.path.exists(filepath) and not self.config.get("resume", True):
            filepath = os.path.join(output_dir, f"{stem}_{counter}{ext}")
            counter += 1

        headers = {}
        mode = "wb"
        existing_size = 0
        if self.config.get("resume", True) and os.path.exists(filepath):
            existing_size = os.path.getsize(filepath)
            if existing_size:
                headers["Range"] = f"bytes={existing_size}-"
                mode = "ab"

        self.logger.info(f"Downloading: {os.path.basename(filepath)}")
        try:
            with self.session.get(url, stream=True, timeout=self.config["download_timeout"], headers=headers) as r:
                if r.status_code == 416:
                    self.logger.success(f"Already complete: {filepath}")
                    return filepath
                if headers and r.status_code != 206:
                    mode = "wb"
                    existing_size = 0
                r.raise_for_status()

                total = int(r.headers.get("content-length", 0)) + existing_size
                downloaded = existing_size
                last_pct = -1
                with open(filepath, mode + ("" if "b" in mode else "b")) as f:
                    for chunk in r.iter_content(chunk_size=1024 * 64):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            pct = int(downloaded / total * 100)
                            if pct != last_pct and pct % 10 == 0:
                                self.logger.info(f"  Progress: {pct}%")
                                last_pct = pct

            size_mb = os.path.getsize(filepath) / (1024 * 1024)
            self.logger.success(f"Saved: {filepath} ({size_mb:.1f} MB)")
            self.found_files.append(filepath)
            return filepath
        except Exception as e:
            self.logger.error(f"Download failed: {e}")
            if os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            return None


class MovieBoxHunter:
    def __init__(self, config: dict[str, Any] | None = None):
        self.config = DEFAULT_CONFIG.copy()
        if config:
            self.config.update(config)
        self.logger = Logger(self.config.get("log_file"), bool(self.config.get("verbose")))
        self.storage = StorageManager(self.config, self.logger)
        self.scanner = QRScanner(self.config, self.logger)
        self.network = NetworkManager(self.config, self.logger)
        self.hunter = FileHunter(self.config, self.logger)
        self.qr_history = QRHistory(self.config["processed_qr_db"])
        self.total_files = 0
        self.is_processing = False

    def handle_qr(self, qr_data: str) -> None:
        self._process_qr(qr_data, force=False)

    def _process_qr(self, qr_data: str, force: bool = False) -> None:
        if self.is_processing:
            self.logger.info("Still processing; ignoring QR")
            return
        if not force and self.qr_history.is_processed(qr_data):
            self.logger.info("Duplicate QR; skipping")
            return

        if not force:
            self.qr_history.mark_processed(qr_data)
        self.is_processing = True
        try:
            if qr_data.startswith("WIFI:"):
                self._handle_wifi_qr(qr_data)
            elif qr_data.startswith("DIRECT:"):
                self._handle_direct_qr(qr_data)
            elif qr_data.startswith(("http://", "https://")):
                self._handle_url_qr(qr_data)
            else:
                self.logger.warn(f"Unknown QR format: {qr_data[:80]}")
        except Exception as e:
            self.logger.error(f"Error processing QR: {e}")
            if self.config.get("verbose"):
                raise
        finally:
            self.is_processing = False
            self.logger.info("Ready for next QR code.")

    def _handle_wifi_qr(self, qr_data: str) -> None:
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX SHARE QR CODE DETECTED")
        self.logger.info("=" * 50)
        network = self.network.parse_wifi_qr(qr_data)
        self.logger.info(f"Network SSID: {network.get('ssid')}")
        self.logger.info(f"Security:     {network.get('security')}")

        session_dir = self.storage.session_dir()
        gateway = self.network.connect_to_hotspot(network)
        if not gateway:
            self.logger.error("Failed to connect to hotspot.")
            return

        server_info = self.hunter.discover_server(gateway)
        if not server_info:
            self.logger.error("No MovieBox HTTP server found.")
            self.network.disconnect()
            return

        downloaded = self.hunter.crawl_and_download(server_info, session_dir)
        self._finish_session(session_dir, downloaded, {"gateway": gateway, "server": server_info.get("base_url")})
        self.network.disconnect()

    def _handle_direct_qr(self, qr_data: str) -> None:
        info = self.network.parse_direct_qr(qr_data)
        session_dir = self.storage.session_dir()
        base_url = f"http://{info['ip']}:{info['port']}"
        server_info = {"base_url": base_url, "port": info["port"], "endpoint": "/", "direct_video_url": None}
        downloaded = self.hunter.crawl_and_download(server_info, session_dir)
        self._finish_session(session_dir, downloaded, {"server": base_url, "direct_key_present": bool(info.get("key"))})

    def _handle_url_qr(self, qr_data: str) -> None:
        moviebox_share = self._parse_moviebox_share_url(qr_data)
        if moviebox_share:
            self._handle_moviebox_share_url(moviebox_share, qr_data)
            return

        session_dir = self.storage.session_dir()
        downloaded = []
        parsed = urlparse(qr_data)
        if self.hunter._looks_like_media_url(qr_data):
            path = self.hunter._download_file(qr_data, session_dir)
            if path:
                downloaded.append(path)
        else:
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            server_info = {"base_url": base_url, "endpoint": parsed.path or "/", "direct_video_url": None}
            downloaded = self.hunter.crawl_and_download(server_info, session_dir)
        self._finish_session(session_dir, downloaded, {"source": SensitiveFormatter.redact(qr_data)})

    def _parse_moviebox_share_url(self, qr_data: str) -> dict[str, str] | None:
        parsed = urlparse(qr_data)
        query = parse_qs(parsed.query)

        def first(name: str) -> str:
            return query.get(name, [""])[0]

        ssid = first("mb_wifi_ssid")
        password = first("mb_wifi_pwd")
        ip = first("mb_ip")
        endpoint = first("type")
        if not ssid or not ip:
            return None

        return {
            "ssid": ssid,
            "password": password,
            "ip": ip,
            "endpoint": endpoint,
            "security": "WPA",
            "device": first("mb_device"),
            "app_version": first("mb_vn"),
            "raw_url": qr_data,
        }

    def _handle_moviebox_share_url(self, share: dict[str, str], qr_data: str) -> None:
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX WIFI HANDOFF QR DETECTED")
        self.logger.info("=" * 50)
        self.logger.info(f"Network SSID: {share['ssid']}")
        self.logger.info(f"Device IP:    {share['ip']}")

        session_dir = self.storage.session_dir()
        network = {
            "ssid": share["ssid"],
            "password": share["password"],
            "security": share["security"],
            "type": share["security"],
        }
        gateway = self.network.connect_to_hotspot(network)
        if not gateway:
            self.logger.error("Failed to connect to MovieBox hotspot.")
            self._finish_session(
                session_dir,
                [],
                {"source": SensitiveFormatter.redact(qr_data), "moviebox_ip": share["ip"]},
            )
            return

        extra_endpoints = [share["endpoint"]] if share.get("endpoint") else None
        server_info = self.hunter.discover_server(share["ip"], extra_endpoints=extra_endpoints)
        if not server_info and gateway != share["ip"]:
            self.logger.warn("MovieBox IP did not respond; trying WiFi gateway.")
            server_info = self.hunter.discover_server(gateway, extra_endpoints=extra_endpoints)
        if not server_info:
            self.logger.warn("Common MovieBox ports did not respond; sweeping advertised device IP.")
            server_info = self.hunter.discover_server_by_port_sweep(share["ip"], extra_endpoints=extra_endpoints)
        if not server_info and gateway != share["ip"]:
            self.logger.warn("No hidden service on advertised IP; sweeping WiFi gateway.")
            server_info = self.hunter.discover_server_by_port_sweep(gateway, extra_endpoints=extra_endpoints)

        if not server_info:
            self.logger.error("No MovieBox HTTP server found after connecting to hotspot.")
            self._finish_session(
                session_dir,
                [],
                {
                    "source": SensitiveFormatter.redact(qr_data),
                    "moviebox_ip": share["ip"],
                    "gateway": gateway,
                },
            )
            self.network.disconnect()
            return

        downloaded = self.hunter.crawl_and_download(server_info, session_dir)
        self._finish_session(
            session_dir,
            downloaded,
            {
                "source": SensitiveFormatter.redact(qr_data),
                "moviebox_ip": share["ip"],
                "gateway": gateway,
                "server": server_info.get("base_url"),
            },
        )
        self.network.disconnect()

    def _finish_session(self, session_dir: str, downloaded: list[str], extra: dict[str, Any]) -> None:
        self.total_files += len(downloaded)
        if downloaded:
            self.logger.success(f"Session complete: {len(downloaded)} file(s) downloaded.")
        else:
            self.logger.warn("No files were downloaded this session.")

        report = {
            "timestamp": datetime.now().isoformat(),
            "files": downloaded,
            "file_count": len(downloaded),
            "total_size_mb": round(sum(os.path.getsize(f) for f in downloaded if os.path.exists(f)) / (1024 * 1024), 2),
            **extra,
        }
        self.storage.write_report(session_dir, report)

    def run_file(self, image_path: str) -> None:
        self.storage.initialize()
        qr_codes = self.scanner.decode_image(image_path)
        if not qr_codes:
            self.logger.warn(f"No QR code found in image: {image_path}")
            return
        for qr_data in qr_codes:
            self._process_qr(qr_data, force=True)

    def run(self) -> None:
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER")
        self.logger.info("=" * 50)
        self.storage.initialize()
        self.logger.info(f"QR history: {len(self.qr_history.hashes)} unique QR codes tracked")
        self.scanner.scan_forever(self.handle_qr)
        self.logger.info("=" * 50)
        self.logger.info(f"SHUTDOWN - Total files downloaded: {self.total_files}")
        self.logger.info("=" * 50)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scan MovieBox share QR codes and download media files.")
    parser.add_argument("-c", "--camera", type=int, default=DEFAULT_CONFIG["camera_id"], help="Camera device ID")
    parser.add_argument("-o", "--output", default=DEFAULT_CONFIG["download_dir"], help="Download directory")
    parser.add_argument("-f", "--file", help="Scan a single image file instead of using camera")
    parser.add_argument("--no-resume", action="store_true", help="Disable partial download resume")
    parser.add_argument("--workers", type=int, default=DEFAULT_CONFIG["workers"], help="Max parallel downloads")
    parser.add_argument("--timeout", type=int, default=DEFAULT_CONFIG["download_timeout"], help="Download timeout in seconds")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")
    parser.add_argument("--log-file", default=DEFAULT_CONFIG["log_file"], help="Log file path")
    return parser


def config_from_args(args: argparse.Namespace) -> dict[str, Any]:
    config = DEFAULT_CONFIG.copy()
    config.update(
        {
            "camera_id": args.camera,
            "download_dir": args.output,
            "resume": not args.no_resume,
            "workers": args.workers,
            "download_timeout": args.timeout,
            "verbose": args.verbose,
            "log_file": args.log_file,
        }
    )
    return config


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    hunter = MovieBoxHunter(config_from_args(args))
    if args.file:
        hunter.run_file(args.file)
    else:
        hunter.run()
    return 0


if __name__ == "__main__":
    def signal_handler(_sig: int, _frame: Any) -> None:
        print("\n[!] Shutting down...")
        raise SystemExit(0)

    signal.signal(signal.SIGINT, signal_handler)
    raise SystemExit(main())
