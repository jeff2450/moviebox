#!/usr/bin/env python3
"""
MovieBox QR Hunter — Windows / VS Code Version
Scans MovieBox share QR codes, connects to hotspots (manual WiFi step on Windows),
downloads all available media files, and stores them locally.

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
from datetime import datetime
from pyzbar.pyzbar import decode
from pathlib import Path

# ─── CONFIGURATION ───────────────────────────────────────────────────────────

CONFIG = {
    "camera_id": 0,                        # 0 = default webcam
    "scan_interval": 0.5,                  # Seconds between QR scans
    "server_probe_timeout": 3,             # Per-endpoint probe timeout
    "download_dir": "./moviebox_captures", # Output folder
    "common_ports": [80, 8080, 8000, 8888, 3000, 5000],
    "probe_endpoints": [
        "/", "/files", "/download", "/downloads",
        "/api/files", "/share", "/list", "/video",
        "/movies", "/media", "/storage",
    ],
    "log_file": "moviebox_hunter.log",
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

# ─── STORAGE MANAGER ─────────────────────────────────────────────────────────

class StorageManager:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.base_dir = None

    def initialize(self):
        self.base_dir = os.path.abspath(self.config["download_dir"])
        Path(self.base_dir).mkdir(parents=True, exist_ok=True)
        self.logger.info(f"Storage initialized at {self.base_dir}")
        return self.base_dir

    def session_dir(self):
        s = datetime.now().strftime("%Y%m%d_%H%M%S")
        d = os.path.join(self.base_dir, f"session_{s}")
        Path(d).mkdir(parents=True, exist_ok=True)
        return d

# ─── QRScanner ────────────────────────────────────────────────────────
class QRScanner:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.camera = None
        self.running = False
        self.qr_detector = cv2.QRCodeDetector()

    def start(self):
        try:
            self.camera = cv2.VideoCapture(self.config["camera_id"])
            if not self.camera.isOpened():
                self.logger.error("Cannot open camera. Check camera_id or permissions.")
                return False
            self.camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            self.camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            self.running = True
            self.logger.info("Camera initialized")
            return True
        except Exception as e:
            self.logger.error(f"Camera error: {e}")
            return False

    def stop(self):
        self.running = False
        if self.camera:
            self.camera.release()
        cv2.destroyAllWindows()

    def scan_forever(self, on_qr):
        if not self.start():
            self.logger.error("Could not start camera. Exiting.")
            return

        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER — RUNNING")
        self.logger.info("Align the QR code inside the green frame")
        self.logger.info("Press 'q' in the camera window to quit")
        self.logger.info("=" * 50)

        # Frame dimensions for the guide box
        frame_w = 640
        frame_h = 480
        box_size = 280  # Size of the scan guide box
        box_x1 = (frame_w - box_size) // 2
        box_y1 = (frame_h - box_size) // 2
        box_x2 = box_x1 + box_size
        box_y2 = box_y1 + box_size

        # Corner line length for the guide box
        corner_len = 30

        last_detected = None
        frames_since_detection = 0
        min_frames_confirmed = 3  # Must see QR for this many frames before triggering

        try:
            while self.running:
                ret, frame = self.camera.read()
                if not ret:
                    time.sleep(1)
                    continue

                # Create a copy for drawing
                display = frame.copy()

                # ── Draw the scan guide frame ──
                # Outer semi-transparent overlay (darkens outside the scan area)
                overlay = display.copy()
                cv2.rectangle(overlay, (0, 0), (frame_w, box_y1), (0, 0, 0), -1)
                cv2.rectangle(overlay, (0, box_y2), (frame_w, frame_h), (0, 0, 0), -1)
                cv2.rectangle(overlay, (0, box_y1), (box_x1, box_y2), (0, 0, 0), -1)
                cv2.rectangle(overlay, (box_x2, box_y1), (frame_w, box_y2), (0, 0, 0), -1)
                cv2.addWeighted(overlay, 0.4, display, 0.6, 0, display)

                # Corner brackets (green)
                bracket_color = (0, 255, 0)
                bracket_thick = 3
                # Top-left corner
                cv2.line(display, (box_x1, box_y1), (box_x1 + corner_len, box_y1), bracket_color, bracket_thick)
                cv2.line(display, (box_x1, box_y1), (box_x1, box_y1 + corner_len), bracket_color, bracket_thick)
                # Top-right corner
                cv2.line(display, (box_x2, box_y1), (box_x2 - corner_len, box_y1), bracket_color, bracket_thick)
                cv2.line(display, (box_x2, box_y1), (box_x2, box_y1 + corner_len), bracket_color, bracket_thick)
                # Bottom-left corner
                cv2.line(display, (box_x1, box_y2), (box_x1 + corner_len, box_y2), bracket_color, bracket_thick)
                cv2.line(display, (box_x1, box_y2), (box_x1, box_y2 - corner_len), bracket_color, bracket_thick)
                # Bottom-right corner
                cv2.line(display, (box_x2, box_y2), (box_x2 - corner_len, box_y2), bracket_color, bracket_thick)
                cv2.line(display, (box_x2, box_y2), (box_x2, box_y2 - corner_len), bracket_color, bracket_thick)

                # Scan line animation (moving horizontal line inside the box)
                scan_line_y = box_y1 + int((time.time() * 100) % box_size)
                cv2.line(display, (box_x1 + 10, scan_line_y), (box_x2 - 10, scan_line_y),
                         (0, 255, 0), 1, cv2.LINE_AA)

                # Instruction text
                cv2.putText(display, "Align QR code inside the frame",
                            (frame_w // 2 - 130, box_y2 + 30),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 200), 1)

                # ── Detect QR Code ──
                data = None

                # Method 1: pyzbar on full frame (highly reliable)
                try:
                    from pyzbar.pyzbar import decode as pyzbar_decode
                    decoded_objects = pyzbar_decode(frame)
                    for obj in decoded_objects:
                        data = obj.data.decode("utf-8")
                        if obj.polygon:
                            pts = np.array([(p.x, p.y) for p in obj.polygon], np.int32)
                            cv2.polylines(display, [pts], True, (0, 255, 0), 3)
                            cx = int(pts[:, 0].mean())
                            cy = int(pts[:, 1].mean())
                            cv2.putText(display, "QR", (cx - 15, cy - 15),
                                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)
                        break
                except Exception as e:
                    self.logger.warn(f"pyzbar error: {e}")

                # Method 2: OpenCV QR detector on full frame (fallback)
                if not data:
                    try:
                        ret_qr, decoded_info, points, _ = self.qr_detector.detectAndDecodeMulti(frame)
                        if ret_qr and decoded_info:
                            for i, info in enumerate(decoded_info):
                                if info:
                                    data = info
                                    pts = points[i]
                                    if pts is not None:
                                        pts = pts.astype(int)
                                        cv2.polylines(display, [pts], True, (0, 255, 0), 3)
                                        cx = int(pts[:, 0].mean())
                                        cy = int(pts[:, 1].mean())
                                        cv2.putText(display, "QR", (cx - 15, cy - 15),
                                                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)
                                    break
                    except Exception as e:
                        pass

                # ── Handle Detection ──
                if data:
                    if data == last_detected:
                        frames_since_detection += 1
                    else:
                        last_detected = data
                        frames_since_detection = 0

                    # Show detection confirmation
                    cv2.putText(display, f"QR LOCKED: {frames_since_detection}/{min_frames_confirmed}",
                                (frame_w // 2 - 100, 30),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)

                    # Change frame color to indicate detection
                    cv2.rectangle(display, (box_x1, box_y1), (box_x2, box_y2), (0, 255, 0), 5)

                    # Confirm detection after stable frames
                    if frames_since_detection >= min_frames_confirmed:
                        cv2.putText(display, "QR CODE DETECTED!", (frame_w // 2 - 120, box_y2 + 60),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)

                        self.logger.success(f"QR Code detected (confirmed over {min_frames_confirmed} frames)!")
                        self.logger.info(f"Raw data: {data}")

                        cv2.imshow("MovieBox Hunter", display)
                        cv2.waitKey(500)

                        on_qr(data)
                        last_detected = None
                        frames_since_detection = 0
                        time.sleep(2)
                else:
                    last_detected = None
                    frames_since_detection = 0

                # Show the display
                cv2.imshow("MovieBox Hunter", display)
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    self.logger.info("User pressed 'q' — stopping")
                    break

                time.sleep(self.config["scan_interval"])

        except KeyboardInterrupt:
            self.logger.info("Interrupted by user")
        finally:
            self.stop()

 # ─── NETWORK MANAGER (Windows-compatible) ────────────────────────────────────

class NetworkManager:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger

    def parse_wifi_qr(self, data):
        """Parse WIFI:S:ssid;T:security;P:password;;"""
        network = {}
        m = re.search(r'S:([^;]*)', data)
        if m: network["ssid"] = m.group(1)
        m = re.search(r'T:([^;]*)', data)
        if m: network["security"] = m.group(1)
        m = re.search(r'P:([^;]*)', data)
        if m: network["password"] = m.group(1)
        return network

    def connect_to_hotspot(self, network):
        """
        Windows-compatible hotspot connection.
        On Windows we can't auto-connect via command line easily,
        so we guide the user to connect manually.
        """
        ssid = network.get("ssid", "Unknown")
        pwd = network.get("password", "(no password)")

        self.logger.info("-" * 50)
        self.logger.info(f"STEP: Connect to the MovieBox hotspot")
        self.logger.info(f"  SSID:     {ssid}")
        self.logger.info(f"  Password: {pwd}")
        self.logger.info("-" * 50)
        self.logger.info("Please connect your computer to that WiFi network now.")
        input("  Press ENTER after you are connected... ")

        # Give Windows time to assign an IP
        self.logger.info("Waiting for network connection to stabilize...")
        time.sleep(5)

        # Try to find the gateway
        gw = self._get_gateway()
        if gw:
            self.logger.success(f"Detected gateway: {gw}")
            return gw

        # If gateway detection fails, ask user
        self.logger.warn("Could not auto-detect gateway IP.")
        gw = input("  Enter the hotspot gateway IP (e.g., 192.168.43.1): ").strip()
        return gw if gw else None

    def _get_gateway(self):
        """Get default gateway IP"""
        try:
            gws = netifaces.gateways()
            default = gws.get("default", {})
            if netifaces.AF_INET in default:
                return default[netifaces.AF_INET][0]
        except Exception as e:
            self.logger.warn(f"Gateway detection error: {e}")

        # Try common hotspot gateway IPs
        for gw in ["192.168.43.1", "192.168.0.1", "192.168.1.1", "10.0.0.1"]:
            if self._ping(gw):
                return gw
        return None

    def _ping(self, ip):
        """Ping an IP address (works on Windows too)"""
        try:
            param = "-n" if sys.platform == "win32" else "-c"
            r = subprocess.run(
                ["ping", param, "1", "-w", "2000", ip],
                capture_output=True, timeout=5
            )
            return r.returncode == 0
        except:
            return False

    def disconnect(self):
        """On Windows, guide user to disconnect"""
        self.logger.info("You can now disconnect from the MovieBox hotspot.")
        self.logger.info("(The scanner will wait for the next QR code...)")

# ─── FILE HUNTER / HTTP CRAWLER ─────────────────────────────────────────────

class FileHunter:
    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        self.found_files = []

    def discover_server(self, gateway_ip):
        """
        Probe the hotspot gateway to find the MovieBox HTTP server.
        """
        self.logger.info(f"Scanning {gateway_ip} for HTTP file server...")

        for port in self.config["common_ports"]:
            for endpoint in self.config["probe_endpoints"]:
                url = f"http://{gateway_ip}:{port}{endpoint}"
                try:
                    r = self.session.get(url, timeout=self.config["server_probe_timeout"])
                    if r.status_code == 200:
                        ct = r.headers.get("Content-Type", "")
                        cl = r.headers.get("Content-Length", "unknown")
                        self.logger.success(f"Found server at {url}")
                        self.logger.info(f"  Content-Type: {ct}")
                        self.logger.info(f"  Content-Length: {cl}")

                        # If it's directly a video stream
                        if any(v in ct for v in ["video/", "octet-stream"]):
                            self.logger.success("Direct video stream detected!")
                            return {
                                "base_url": f"http://{gateway_ip}:{port}",
                                "direct_video_url": url,
                                "content_type": ct,
                            }

                        # Otherwise, it's a directory listing or webpage
                        return {
                            "base_url": f"http://{gateway_ip}:{port}",
                            "direct_video_url": None,
                            "endpoint": endpoint,
                            "html_snippet": r.text[:500],
                        }

                except requests.exceptions.ConnectionError:
                    continue
                except requests.exceptions.ReadTimeout:
                    continue
                except Exception as e:
                    continue

        self.logger.warn(f"No HTTP server found on {gateway_ip}")
        return None

    def crawl_and_download(self, server_info, output_dir):
        """
        Crawl the server and download all media files.
        """
        base_url = server_info["base_url"]
        downloaded_files = []

        # Case 1: Direct video URL
        if server_info.get("direct_video_url"):
            self.logger.info("Downloading direct video stream...")
            path = self._download_file(server_info["direct_video_url"], output_dir)
            if path:
                downloaded_files.append(path)
            return downloaded_files

        # Case 2: Crawl directory listing
        self.logger.info("Crawling server for media files...")
        discovered_urls = set()

        # Check all probe endpoints for links
        for endpoint in self.config["probe_endpoints"]:
            url = f"{base_url}{endpoint}"
            try:
                r = self.session.get(url, timeout=5)
                if r.status_code == 200:
                    # Extract all links
                    links = re.findall(r'href=["\']([^"\']+)["\']', r.text)
                    links += re.findall(r'src=["\']([^"\']+)["\']', r.text)
                    links += re.findall(r'data-url=["\']([^"\']+)["\']', r.text)

                    for link in links:
                        link = link.split("?")[0]  # Remove query params
                        if link and not link.startswith("#") and not link.startswith("javascript"):
                            # Make absolute URL if relative
                            if link.startswith("http"):
                                discovered_urls.add(link)
                            else:
                                discovered_urls.add(
                                    base_url.rstrip("/") + "/" + link.lstrip("/")
                                )
            except:
                continue

        # Filter for media files only
        media_extensions = [
            ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv",
            ".webm", ".m4v", ".mpg", ".mpeg", ".3gp", ".ts"
        ]
        media_urls = []
        for url in discovered_urls:
            if any(url.lower().endswith(ext) for ext in media_extensions):
                media_urls.append(url)

        self.logger.info(f"Found {len(media_urls)} media file(s) via crawling")

        # Case 3: Brute force common filenames
        if not media_urls:
            self.logger.info("No media found via crawling. Trying brute force names...")
            common_names = [
                "movie.mp4", "video.mp4", "film.mp4", "download.mp4",
                "output.mp4", "media.mp4", "1.mp4", "movie.mkv",
                "video.mkv", "stream.mp4", "file.mp4", "Movie.mp4",
                "movie_1.mp4", "movie_2.mp4", "mv.mp4", "vid.mp4",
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
                except:
                    continue

        # Download all found files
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

        # Avoid overwriting existing files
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
        self.total_files = 0
        self.is_processing = False

    def handle_qr(self, qr_data):
        """Callback when a QR code is detected."""
        if self.is_processing:
            self.logger.info("Still processing previous QR — ignoring")
            return

        self.is_processing = True
        try:
            # ── WiFi QR Code ──
            if qr_data.startswith("WIFI:"):
                self.logger.info("=" * 50)
                self.logger.info("MOVIEBOX SHARE QR CODE DETECTED!")
                self.logger.info("=" * 50)

                # Parse network details
                network = self.network.parse_wifi_qr(qr_data)
                self.logger.info(f"Network SSID: {network.get('ssid')}")
                self.logger.info(f"Password:     {network.get('password', '(none)')}")

                # Create session directory
                session_dir = self.storage.session_dir()
                self.logger.info(f"Session output: {session_dir}")

                # Connect to hotspot (manual on Windows)
                gateway = self.network.connect_to_hotspot(network)
                if not gateway:
                    self.logger.error("Failed to connect to hotspot. Skipping.")
                    return

                # Discover the HTTP server
                server_info = self.hunter.discover_server(gateway)
                if not server_info:
                    self.logger.error("No MovieBox HTTP server found. Skipping.")
                    self.network.disconnect()
                    return

                # Crawl and download
                downloaded = self.hunter.crawl_and_download(server_info, session_dir)

                if downloaded:
                    self.total_files += len(downloaded)
                    self.logger.success(f"Session complete! {len(downloaded)} file(s) downloaded.")

                    # Write session report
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

                # Disconnect
                self.network.disconnect()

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

    def run(self):
        """Start the hunter."""
        print()
        self.logger.info("=" * 50)
        self.logger.info("MOVIEBOX QR HUNTER — WINDOWS EDITION")
        self.logger.info("=" * 50)
        print()

        # Initialize storage
        self.storage.initialize()
        print()

        # Start scanning
        self.scanner.scan_forever(self.handle_qr)

        # Shutdown summary
        print()
        self.logger.info("=" * 50)
        self.logger.info(f"SHUTDOWN — Total files downloaded: {self.total_files}")
        self.logger.info("=" * 50)


# ─── ENTRY POINT ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Handle Ctrl+C gracefully
    def signal_handler(sig, frame):
        print("\n\n[!] Shutting down...")
        sys.exit(0)
    signal.signal(signal.SIGINT, signal_handler)

    hunter = MovieBoxHunter()
    hunter.run()