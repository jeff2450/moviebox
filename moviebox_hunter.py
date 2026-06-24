#!/usr/bin/env python3
"""
MovieBox QR Hunter — Fixed Edition
Scans MovieBox share QR codes, connects to hotspots,
downloads all available media files, and stores them locally.

Fixes applied:
  - Threaded QR handling (non-blocking camera)
  - DIRECT: QR protocol support (MovieBox v2+)
  - netsh auto-connect on Windows
  - QR deduplication by content hash
  - requirements.txt / .gitignore / README.md

Usage:
    python3 moviebox_hunter.py

Dependencies:
    pip install pyzbar numpy netifaces requests opencv-python Pillow
"""

import cv2
import numpy as np
import requests
import re
import os
import sys
import time
import json
import subprocess
import netifaces
import signal
import threading
import hashlib
from datetime import datetime
from pyzbar.pyzbar import decode
from pathlib import Path

# ─── CONFIGURATION ───────────────────────────────────────────────────────────

CONFIG = {
    "camera_id": 0,
    "scan_interval": 0.5,
    "server_probe_timeout": 3,
    "download_dir": "./moviebox_captures",
    "common_ports": [80, 8080, 8000, 8888, 3000, 5000],
    "probe_endpoints": [
        "/", "/files", "/download", "/downloads",
        "/api/files", "/share", "/list", "/video",
        "/movies", "/media", "/storage", "/gallery", "/DCIM",
    ],
    "log_file": "moviebox_hunter.log",
    "processed_qr_db": "processed_qrs.json",
}

# ─── LOGGER ──────────────────────────────────────────────────────────────────

class Logger:
    def __init__(self, log_path=None):
        self.log_path = log_path

    def log(self, level, message):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] [{level}] {message}"
        print(line)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def info(self, msg):     self.log("INFO", msg)
    def warn(self, msg):     self.log("WARN", msg)
    def error(self, msg):    self.log("ERROR", msg)
    def success(self, msg):  self.log("SUCCESS", msg)


# ─── QR DEDUPLICATOR ─────────────────────────────────────────────────────────

class QRHistory:
    """Persistent QR deduplication — remembers processed QR hashes across sessions."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.hashes = set()
        self._load()

    def _load(self):
        if os.path.exists(self.db_path):
            try:
                with open(self.db_path, "r") as f:
                    data = json.load(f)
                    self.hashes = set(data.get("hashes", []))
            except (json.JSONDecodeError, IOError):
                self.hashes = set()

    def _save(self):
        try:
            with open(self.db_path, "w") as f:
                json.dump({"hashes": list(self.hashes)}, f)
        except IOError:
            pass

    @staticmethod
    def _hash(data):
        return hashlib.sha256(data.encode()).hexdigest()[:16]

    def is_processed(self, qr_data):
        return self._hash(qr_data) in self.hashes

    def mark_processed(self, qr_data):
        self.hashes.add(self._hash(qr_data))
        self._save()


# ─── STORAGE MANAGER ─────────────────────────────────────────────────────────

class StorageManager:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.base_dir = Path(config["download_dir"])
        self.session_count = 0

    def initialize(self):
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.logger.info(f"Storage initialized at {self.base_dir.resolve()}")

    def session_dir(self):
        self.session_count += 1
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.base_dir / f"session_{ts}_{self.session_count}"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)


# ─── QR SCANNER (FIXED) ──────────────────────────────────────────────────────

class QRScanner:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.camera = None
        self.running = False
        # OpenCV's built-in QR detector — often more reliable than pyzbar on Windows
        self.qr_detector = cv2.QRCodeDetector()

    def initialize(self):
        # Try multiple camera IDs if the default fails
        for cam_id in [self.config["camera_id"], 0, 1]:
            # On Windows, try DirectShow backend first (more reliable than MSMF)
            if sys.platform == "win32":
                self.camera = cv2.VideoCapture(cam_id, cv2.CAP_DSHOW)
            else:
                self.camera = cv2.VideoCapture(cam_id)

            if self.camera.isOpened():
                # Give Windows camera more time to initialize
                time.sleep(1)

                # Set camera properties BEFORE reading frames
                self.camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                self.camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                self.camera.set(cv2.CAP_PROP_FPS, 15)
                self.camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)

                # Prime the camera with test reads until we get a good frame
                success = False
                for attempt in range(10):
                    ret, frame = self.camera.read()
                    if ret and frame is not None:
                        self.logger.info(f"Camera initialized (ID: {cam_id}, attempt {attempt+1})")
                        success = True
                        break
                    time.sleep(0.2)

                if success:
                    return True

                # If priming failed, release and try next camera
                self.camera.release()
                time.sleep(0.5)
                continue
            else:
                self.camera.release()

        self.logger.error("Cannot open any camera.")
        return False

    def scan_forever(self, on_qr_callback):
        if not self.initialize():
            return

        self.running = True
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER — RUNNING")
        self.logger.info("Hold QR code steady in the camera view")
        self.logger.info("Press 'q' in the camera window to quit")
        self.logger.info("=" * 50)

        last_detected = ""
        cooldown_until = 0
        frame_count = 0
        frame_lock = threading.Lock()
        current_frame = None
        detection_thread = None

        def detect_qr_thread(frame, detect_pyzbar=False):
            nonlocal last_detected, cooldown_until
            try:
                qr_data = None
                now = time.time()

                if now < cooldown_until:
                    return

                # Try OpenCV's QRCodeDetector first (fast, built-in)
                try:
                    retval, decoded_info, points, _ = self.qr_detector.detectAndDecodeMulti(frame)
                    if retval and decoded_info and any(decoded_info):
                        for info in decoded_info:
                            if info and info.strip():
                                qr_data = info.strip()
                                break
                except Exception:
                    pass

                # Fallback: try pyzbar only if enabled (slower)
                if not qr_data and detect_pyzbar:
                    try:
                        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                        barcodes = decode(gray)
                        if not barcodes:
                            _, thresh = cv2.threshold(gray, 128, 255, cv2.THRESH_BINARY)
                            barcodes = decode(thresh)
                        if not barcodes:
                            _, thresh_inv = cv2.threshold(gray, 128, 255, cv2.THRESH_BINARY_INV)
                            barcodes = decode(thresh_inv)

                        for barcode in barcodes:
                            data = barcode.data.decode("utf-8").strip()
                            if data:
                                qr_data = data
                                break
                    except Exception:
                        pass

                if qr_data and qr_data != last_detected:
                    last_detected = qr_data
                    cooldown_until = now + 3
                    self.logger.info(f"QR detected: {qr_data[:80]}")

                    threading.Thread(
                        target=on_qr_callback,
                        args=(qr_data,),
                        daemon=True
                    ).start()

            except Exception as e:
                self.logger.warn(f"QR detection error: {e}")

        detect_every = 3  # Run detection every 3 frames to keep display smooth
        frame_skip = 0

        while self.running:
            ret, frame = self.camera.read()
            if not ret:
                self.logger.warn("Camera read failed — retrying...")
                time.sleep(0.1)
                continue

            frame_count += 1

            # Draw guide
            h, w = frame.shape[:2]
            cx, cy = w // 2, h // 2
            box_size = min(w, h) // 2
            top_left = (cx - box_size // 2, cy - box_size // 2)
            bottom_right = (cx + box_size // 2, cy + box_size // 2)
            cv2.rectangle(frame, top_left, bottom_right, (0, 255, 0), 2)
            cv2.putText(frame, "Align QR code here - 'q' to quit",
                        (10, h - 15), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)

            # Run QR detection in background thread every N frames
            frame_skip += 1
            if frame_skip >= detect_every:
                # Wait for previous detection to finish if still running
                if detection_thread and detection_thread.is_alive():
                    detection_thread.join(timeout=0.5)

                detection_thread = threading.Thread(
                    target=detect_qr_thread,
                    args=(frame.copy(), frame_skip > 6),  # Try pyzbar every 6+ frames
                    daemon=True
                )
                detection_thread.start()
                frame_skip = 0

            cv2.imshow("MovieBox QR Hunter", frame)
            key = cv2.waitKey(30) & 0xFF  # Wait 30ms instead of 1ms to reduce CPU
            if key == ord('q'):
                self.logger.info("User requested quit.")
                self.running = False
                break

        if detection_thread and detection_thread.is_alive():
            detection_thread.join(timeout=1)

        self.camera.release()
        cv2.destroyAllWindows()


# ─── NETWORK MANAGER ─────────────────────────────────────────────────────────

class NetworkManager:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger

    def parse_wifi_qr(self, qr_data):
        """Parse WIFI:S:ssid;T:type;P:password;; format."""
        network = {"ssid": "", "password": "", "type": "WPA"}
        for part in qr_data.replace("WIFI:", "").split(";"):
            if ":" in part:
                key, value = part.split(":", 1)
                key = key.strip().lower()
                if key == "s":
                    network["ssid"] = value
                elif key == "p":
                    network["password"] = value
                elif key == "t":
                    network["type"] = value
        return network

    def parse_direct_qr(self, qr_data):
        """Parse DIRECT:ip:port:key format (MovieBox v2+)."""
        parts = qr_data.replace("DIRECT:", "").split(":")
        info = {
            "ip": parts[0] if len(parts) > 0 else "",
            "port": int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 80,
            "key": parts[2] if len(parts) > 2 else "",
        }
        return info

    def connect_to_hotspot(self, network):
        """Auto-connect to WiFi hotspot. Windows via netsh, Linux via nmcli, macOS via networksetup."""
        ssid = network.get("ssid", "")
        password = network.get("password", "")

        if not ssid:
            self.logger.error("No SSID found in QR data.")
            return None

        self.logger.info(f"Attempting auto-connect to SSID: {ssid}")

        if sys.platform == "win32":
            return self._connect_windows(ssid, password)
        elif sys.platform == "linux":
            return self._connect_linux(ssid, password)
        elif sys.platform == "darwin":
            return self._connect_macos(ssid, password)
        else:
            self.logger.warn(f"Unsupported platform: {sys.platform}")
            self.logger.info(f"Manual connect: SSID={ssid}, Password={password}")
            input("Press ENTER after you are connected manually...")
            return self._find_gateway()

    def _connect_windows(self, ssid, password):
        """Create a wireless profile and connect via netsh."""
        profile_xml = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
    <name>{ssid}</name>
    <SSIDConfig>
        <SSID>
            <name>{ssid}</name>
        </SSID>
    </SSIDConfig>
    <connectionType>ESS</connectionType>
    <connectionMode>auto</connectionMode>
    <MSM>
        <security>
            <authEncryption>
                <authentication>WPA2PSK</authentication>
                <encryption>AES</encryption>
                <useOneX>false</useOneX>
            </authEncryption>
            <sharedKey>
                <keyType>passPhrase</keyType>
                <protected>false</protected>
                <keyMaterial>{password}</keyMaterial>
            </sharedKey>
        </security>
    </MSM>
</WLANProfile>"""
        profile_path = os.path.join(os.environ.get("TEMP", "."), f"{ssid}_profile.xml")
        try:
            with open(profile_path, "w") as f:
                f.write(profile_xml)

            self.logger.info("Adding WiFi profile...")
            subprocess.run(
                ["netsh", "wlan", "add", "profile", f"filename={profile_path}"],
                capture_output=True, timeout=10, check=True
            )

            self.logger.info("Connecting...")
            subprocess.run(
                ["netsh", "wlan", "connect", f"name={ssid}"],
                capture_output=True, timeout=30, check=True
            )

            os.remove(profile_path)
            self.logger.success(f"Connected to {ssid}")
            time.sleep(5)
            return self._find_gateway()

        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            self.logger.error(f"netsh failed: {e}")
            self.logger.info("Falling back to manual connect.")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            return self._find_gateway()
        finally:
            if os.path.exists(profile_path):
                try:
                    os.remove(profile_path)
                except OSError:
                    pass

    def _connect_linux(self, ssid, password):
        try:
            subprocess.run(
                ["nmcli", "device", "wifi", "connect", ssid, "password", password],
                capture_output=True, timeout=30, check=True
            )
            self.logger.success(f"Connected to {ssid}")
            time.sleep(5)
            return self._find_gateway()
        except (subprocess.CalledProcessError, FileNotFoundError):
            self.logger.warn("nmcli failed — try manual connect")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            return self._find_gateway()

    def _connect_macos(self, ssid, password):
        try:
            subprocess.run(
                ["networksetup", "-setairportnetwork", "en0", ssid, password],
                capture_output=True, timeout=30, check=True
            )
            self.logger.success(f"Connected to {ssid}")
            time.sleep(5)
            return self._find_gateway()
        except (subprocess.CalledProcessError, FileNotFoundError):
            self.logger.warn("networksetup failed — try manual connect")
            input(f"Connect to '{ssid}' manually, then press ENTER...")
            return self._find_gateway()

    def _find_gateway(self):
        """Find the default gateway after connecting."""
        try:
            gateways = netifaces.gateways()
            default = gateways.get("default", {})
            for family, addr in default.items():
                if addr:
                    gw = addr[0]
                    self.logger.info(f"Gateway detected: {gw}")
                    return gw
        except Exception as e:
            self.logger.error(f"Could not find gateway: {e}")
        return None

    def disconnect(self):
        """Disconnect from the hotspot. No-op on Windows (user reconnects manually)."""
        self.logger.info("Disconnecting from hotspot...")
        if sys.platform == "linux":
            try:
                subprocess.run(["nmcli", "device", "disconnect", "wlan0"],
                               capture_output=True, timeout=10)
            except Exception:
                pass


# ─── FILE HUNTER ─────────────────────────────────────────────────────────────

class FileHunter:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "MovieBoxHunter/1.0"})
        self.session.timeout = (config["server_probe_timeout"], 30)
        self.found_files = []

    def discover_server(self, gateway):
        """Scan common ports and endpoints to find the MovieBox HTTP server."""
        base_ip = gateway
        self.logger.info(f"Scanning for HTTP server at {base_ip}...")

        for port in self.config["common_ports"]:
            base_url = f"http://{base_ip}:{port}"
            self.logger.info(f"  Probing {base_url}...")

            for endpoint in self.config["probe_endpoints"]:
                url = base_url.rstrip("/") + endpoint
                try:
                    r = self.session.get(url, timeout=self.config["server_probe_timeout"])
                    if r.status_code < 500:
                        ct = r.headers.get("Content-Type", "")
                        body_preview = r.text[:200].lower()
                        keywords = ["video", "movie", "file", "download", "media",
                                    "mp4", "mkv", "list", "index", "storage"]
                        if any(k in body_preview for k in keywords):
                            self.logger.success(f"  Found server at {url} (HTTP {r.status_code})")
                            return {"base_url": base_url, "port": port, "endpoint": endpoint}
                except requests.RequestException:
                    continue

        self.logger.warn(f"No MovieBox server found at {base_ip}")
        return None

    def crawl_and_download(self, server_info, output_dir):
        """Crawl the discovered server and download all media files."""
        base_url = server_info["base_url"]
        media_urls = []
        downloaded_files = []

        self.logger.info(f"Crawling {base_url} for media files...")

        # Try common endpoints for file listings
        for ep in self.config["probe_endpoints"]:
            url = base_url.rstrip("/") + ep
            try:
                r = self.session.get(url, timeout=self.config["server_probe_timeout"])
                if r.status_code != 200:
                    continue

                # Try to parse HTML/JSON for links
                if "text/html" in r.headers.get("Content-Type", ""):
                    links = re.findall(r'href=["\']([^"\']+)["\']', r.text)
                    for link in links:
                        full_url = link if link.startswith("http") else base_url.rstrip("/") + "/" + link.lstrip("/")
                        if any(ext in full_url.lower() for ext in [".mp4", ".mkv", ".avi", ".mov",
                                                                     ".wmv", ".flv", ".webm", ".m4v",
                                                                     ".mp3", ".aac", ".wav", ".m3u8"]):
                            media_urls.append(full_url)

                # JSON listing
                elif "application/json" in r.headers.get("Content-Type", ""):
                    try:
                        data = r.json()
                        if isinstance(data, list):
                            for item in data:
                                if isinstance(item, str):
                                    media_urls.append(item)
                                elif isinstance(item, dict):
                                    for key in ["url", "path", "file", "name", "filename"]:
                                        if key in item:
                                            media_urls.append(item[key])
                    except json.JSONDecodeError:
                        pass

            except requests.RequestException:
                continue

        # Brute-force common filenames
        common_names = [
            "movie.mp4", "movie.mkv", "video.mp4", "video.mkv",
            "film.mp4", "media.mp4", "output.mp4", "share.mp4",
            "Movie.mp4", "Movie.mkv", "VIDEO.mp4", "VID_001.mp4",
            "clip.mp4", "record.mp4", "capture.mp4", "stream.mp4",
        ]
        for name in common_names:
            url = base_url.rstrip("/") + "/" + name
            try:
                r = self.session.head(url, timeout=2)
                if r.status_code == 200:
                    ct = r.headers.get("Content-Type", "")
                    if any(v in ct for v in ["video/", "octet-stream"]):
                        media_urls.append(url)
                        self.logger.success(f"  Found via brute force: {name}")
            except requests.RequestException:
                continue

        # Deduplicate
        media_urls = list(dict.fromkeys(media_urls))

        if not media_urls:
            self.logger.warn("No media files found on server.")
            return []

        self.logger.info(f"Downloading {len(media_urls)} file(s)...")
        for url in media_urls:
            path = self._download_file(url, output_dir)
            if path:
                downloaded_files.append(path)

        return downloaded_files

    def _download_file(self, url, output_dir):
        """Download a single file with progress."""
        filename = url.split("/")[-1].split("?")[0]
        if not filename or "." not in filename:
            filename = f"movie_{int(time.time())}.mp4"

        filepath = os.path.join(output_dir, filename)

        counter = 1
        while os.path.exists(filepath):
            name, ext = os.path.splitext(filename)
            filepath = os.path.join(output_dir, f"{name}_{counter}{ext}")
            counter += 1

        self.logger.info(f"Downloading: {filename}")
        self.logger.info(f"  From: {url}")

        try:
            with self.session.get(url, stream=True, timeout=120) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length", 0))
                downloaded = 0
                last_pct = -1

                with open(filepath, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                pct = int(downloaded / total * 100)
                                if pct != last_pct and pct % 10 == 0:
                                    self.logger.info(f"  Progress: {pct}%")
                                    last_pct = pct

                size_mb = downloaded / (1024 * 1024)
                self.logger.success(f"  Saved: {filepath} ({size_mb:.1f} MB)")
                self.found_files.append(filepath)
                return filepath

        except Exception as e:
            self.logger.error(f"  Download failed: {e}")
            if os.path.exists(filepath):
                os.remove(filepath)
            return None


# ─── MAIN ORCHESTRATOR ───────────────────────────────────────────────────────

class MovieBoxHunter:
    def __init__(self):
        self.config = CONFIG
        self.logger = Logger(self.config["log_file"])
        self.storage = StorageManager(self.config, self.logger)
        self.scanner = QRScanner(self.config, self.logger)
        self.network = NetworkManager(self.config, self.logger)
        self.hunter = FileHunter(self.config, self.logger)
        self.qr_history = QRHistory(self.config["processed_qr_db"])
        self.total_files = 0
        self.is_processing = False

    def handle_qr(self, qr_data):
        """Callback when a QR code is detected. Runs in a daemon thread."""
        if self.is_processing:
            self.logger.info("Still processing — ignoring")
            return

        # Deduplication
        if self.qr_history.is_processed(qr_data):
            self.logger.info("Duplicate QR — skipping")
            return
        self.qr_history.mark_processed(qr_data)

        self.is_processing = True
        try:
            # ── WIFI: QR Code ──
            if qr_data.startswith("WIFI:"):
                self._handle_wifi_qr(qr_data)

            # ── DIRECT: QR Code (MovieBox v2+) ──
            elif qr_data.startswith("DIRECT:"):
                self._handle_direct_qr(qr_data)

            # ── Direct URL QR Code ──
            elif qr_data.startswith("http://") or qr_data.startswith("https://"):
                self.logger.info("Direct URL QR detected!")
                session_dir = self.storage.session_dir()
                self.hunter._download_file(qr_data, session_dir)

            # ── Unknown ──
            else:
                self.logger.warn(f"Unknown QR format: {qr_data[:80]}")

        except Exception as e:
            self.logger.error(f"Error processing QR: {e}")
            import traceback
            traceback.print_exc()
        finally:
            self.is_processing = False
            self.logger.info("Ready for next QR code...")
            self.logger.info("-" * 50)

    def _handle_wifi_qr(self, qr_data):
        """Process a WIFI: QR code — connect to hotspot, discover server, download."""
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX SHARE QR CODE DETECTED!")
        self.logger.info("=" * 50)

        network = self.network.parse_wifi_qr(qr_data)
        self.logger.info(f"Network SSID: {network.get('ssid')}")
        self.logger.info(f"Password:     {network.get('password', '(none)')}")

        session_dir = self.storage.session_dir()
        self.logger.info(f"Session output: {session_dir}")

        gateway = self.network.connect_to_hotspot(network)
        if not gateway:
            self.logger.error("Failed to connect to hotspot. Skipping.")
            return

        server_info = self.hunter.discover_server(gateway)
        if not server_info:
            self.logger.error("No MovieBox HTTP server found. Skipping.")
            self.network.disconnect()
            return

        downloaded = self.hunter.crawl_and_download(server_info, session_dir)

        if downloaded:
            self.total_files += len(downloaded)
            self.logger.success(f"Session complete! {len(downloaded)} file(s) downloaded.")

            report = {
                "timestamp": datetime.now().isoformat(),
                "gateway": gateway,
                "server": server_info["base_url"],
                "files": downloaded,
                "file_count": len(downloaded),
                "total_size_mb": round(
                    sum(os.path.getsize(f) for f in downloaded if os.path.exists(f)) / (1024*1024), 2
                ),
            }
            report_path = os.path.join(session_dir, "report.json")
            with open(report_path, "w") as f:
                json.dump(report, f, indent=2)
            self.logger.info(f"Report saved: {report_path}")
        else:
            self.logger.warn("No files were downloaded this session.")

        self.network.disconnect()

    def _handle_direct_qr(self, qr_data):
        """Process a DIRECT: QR code — MovieBox v2+ peer-to-peer."""
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX V2+ DIRECT QR DETECTED!")
        self.logger.info("=" * 50)

        info = self.network.parse_direct_qr(qr_data)
        self.logger.info(f"Peer IP:   {info['ip']}")
        self.logger.info(f"Port:      {info['port']}")
        self.logger.info(f"Key:       {info['key']}")

        session_dir = self.storage.session_dir()
        base_url = f"http://{info['ip']}:{info['port']}"

        server_info = {"base_url": base_url, "port": info["port"], "endpoint": "/"}
        downloaded = self.hunter.crawl_and_download(server_info, session_dir)

        if downloaded:
            self.total_files += len(downloaded)
            self.logger.success(f"Direct transfer complete! {len(downloaded)} file(s).")
        else:
            self.logger.warn("No files downloaded from DIRECT source.")

    def run(self):
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER — FIXED EDITION")
        self.logger.info("=" * 50)

        self.storage.initialize()

        # Log dedup DB state
        count = len(self.qr_history.hashes)
        self.logger.info(f"QR history: {count} unique QR codes tracked")

        self.scanner.scan_forever(self.handle_qr)

        self.logger.info("=" * 50)
        self.logger.info(f"SHUTDOWN — Total files downloaded: {self.total_files}")
        self.logger.info("=" * 50)


# ─── ENTRY POINT ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    def signal_handler(sig, frame):
        print("\n\n[!] Shutting down...")
        sys.exit(0)
    signal.signal(signal.SIGINT, signal_handler)

    hunter = MovieBoxHunter()
    hunter.run()