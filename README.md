# MovieBox QR Hunter

A cross-platform Python tool that scans MovieBox share QR codes, auto-connects to WiFi hotspots, discovers HTTP file servers, and downloads all available media files automatically.

## Features

- **Real-time QR scanning** — Uses your webcam with a polished overlay UI
- **Cross-platform WiFi auto-connect** — Windows (`netsh`), Linux (`nmcli`/`iw`), macOS (`networksetup`)
- **Smart file discovery** — Crawls directory listings, extracts links, brute-forces common filenames
- **Parallel downloads** — Download multiple files simultaneously with configurable workers
- **Resume support** — Interrupted downloads resume where they left off (HTTP Range)
- **Duplicate detection** — SHA-256 hashing prevents re-downloading the same content
- **HLS/M3U8 support** — Detects streaming playlists in addition to direct video files
- **Progress bars** — Visual progress with `tqdm` for each download
- **Session reports** — JSON reports with timestamps, file lists, and sizes
- **Security** — Input sanitization, password redaction in logs, IP validation
- **Rotating logs** — Automatic log rotation (5 MB chunks, 3 backups)

## Installation

### From PyPI (recommended)

```bash
pip install moviebox-hunter
moviebox-hunter
```

### From Source

```bash
git clone https://github.com/testtt2450-ship-it/moviebox.git
cd moviebox
pip install -r requirements.txt
python moviebox_hunter.py
```

### Android / Termux

MovieBox QR Hunter can run on Android through Termux. Android does not allow a
plain command-line Python process to join WiFi networks directly, so the tool
opens WiFi settings when possible and asks you to connect to the MovieBox
hotspot manually before it discovers the server and downloads files.

```bash
pkg update
pkg install python opencv zbar termux-api
termux-setup-storage
pip install -r requirements-android.txt
python moviebox_hunter.py --output ~/storage/downloads/moviebox_captures
```

For live camera scanning, install the Termux:API Android app and run:

```bash
pkg install termux-api
python moviebox_hunter.py
```

You can also scan a QR image saved on the phone:

```bash
python moviebox_hunter.py --file ~/storage/downloads/moviebox_qr.png
```

### Development Install

```bash
git clone https://github.com/testtt2450-ship-it/moviebox.git
cd moviebox
pip install -r requirements-dev.txt
pytest
```

## Requirements

- Python 3.10+
- Webcam (for QR scanning mode)
- Windows 10/11, Linux, macOS, or Android via Termux

## Dependencies

| Package | Purpose |
|---------|---------|
| `opencv-python` | Webcam capture, QR detection, UI overlay |
| `pyzbar` | Primary QR decoding (ZBar wrapper) |
| `requests` | HTTP server probing & file downloads |
| `numpy` | Array operations for OpenCV |
| `Pillow` | Image processing support |
| `psutil` | Cross-platform network gateway detection |
| `tqdm` | Download progress bars |

## Usage

### Camera Mode (default)

Start scanning QR codes from your webcam:

```bash
moviebox-hunter
```

Align the QR code inside the green frame. Press `q` to quit.
Camera mode uses a low-latency scan loop by default: it requests 30 FPS,
keeps the camera buffer shallow, and checks the newest frame as soon as the
QR detector is free.

### File Mode (scan a saved image)

```bash
moviebox-hunter --file sample_qr.png
```

### Custom Options

```bash
# Use secondary camera
moviebox-hunter --camera 1

# Custom download directory
moviebox-hunter --output ~/Movies/MovieBox

# Disable download resume
moviebox-hunter --no-resume

# More parallel downloads
moviebox-hunter --workers 5

# Longer download timeout
moviebox-hunter --timeout 300

# Verbose debug logging
moviebox-hunter -v

# Custom log file
moviebox-hunter --log-file /var/log/moviebox.log
```

### Full CLI Reference

```
usage: moviebox-hunter [-h] [-c CAMERA] [-o OUTPUT] [-f FILE] [--no-resume]
                       [--workers WORKERS] [--timeout TIMEOUT] [-v]
                       [--log-file LOG_FILE]

Scan MovieBox share QR codes and download media files.

options:
  -h, --help            show this help message and exit
  -c CAMERA, --camera CAMERA
                        Camera device ID (default: 0)
  -o OUTPUT, --output OUTPUT
                        Download directory (default: ./moviebox_captures)
  -f FILE, --file FILE  Scan a single image file instead of using camera
  --no-resume           Disable partial download resume
  --workers WORKERS     Max parallel download workers (default: 3)
  --timeout TIMEOUT     Download timeout in seconds (default: 120)
  -v, --verbose         Enable verbose/debug logging
  --log-file LOG_FILE   Log file path (default: moviebox_hunter.log)
```

## How It Works

1. **Scan QR Code** — The tool opens your webcam and continuously scans for QR codes using both `pyzbar` and OpenCV's QR detector for maximum reliability.

2. **Parse WiFi Credentials** — When a WiFi QR (`WIFI:S:ssid;T:security;P:password;;`) is detected, it extracts the network details.

3. **Auto-Connect** — Uses platform-native tools to connect to the hotspot automatically:
   - **Windows**: `netsh wlan` with auto-generated profile XML
   - **Linux**: `nmcli` (with `iw` fallback)
   - **macOS**: `networksetup`
   - **Android/Termux**: opens WiFi settings when available, then detects the gateway after manual connection

4. **Discover Server** — Probes common ports (80, 8080, 8000, 8888, 3000, 5000) and endpoints to find the MovieBox HTTP file server.

5. **Download Media** — Discovers files by:
   - Crawling HTML directory listings for media links
   - Brute-forcing common filenames (`movie.mp4`, `video.mp4`, etc.)
   - Downloading with resume support and parallel workers

6. **Session Report** — Saves a JSON report with download metadata.

## Project Structure

```
moviebox/
├── moviebox_hunter.py      # Main application
├── tests/                  # Test suite
│   ├── test_network_manager.py
│   ├── test_storage_manager.py
│   ├── test_file_hunter.py
│   ├── test_qr_scanner.py
│   └── test_moviebox_hunter.py
├── pyproject.toml          # Package configuration
├── requirements.txt        # Runtime dependencies
├── requirements-dev.txt    # Development dependencies
├── .gitignore
└── README.md
```

## Architecture

```
┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
│   QRScanner     │────→│  NetworkManager │────→│   FileHunter    │
│  (Webcam + CV)  │     │ (WiFi / Hotspot)│     │ (HTTP Crawler)  │
└─────────────────┘     └─────────────────┘     └─────────────────┘
         │                                               │
         ↓                                               ↓
┌─────────────────┐                           ┌─────────────────┐
│  MovieBoxHunter │←──────────────────────────│ StorageManager  │
│  (Orchestrator) │                           │ (File System)   │
└─────────────────┘                           └─────────────────┘
         │
         ↓
   ┌──────────┐
   │  Logger  │  ← RotatingFileHandler + SensitiveFormatter
   └──────────┘
```

## Testing

Run the test suite with pytest:

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=moviebox_hunter --cov-report=html

# Run specific test file
pytest tests/test_network_manager.py -v
```

## Security Features

- **Password redaction** — WiFi passwords are automatically redacted in log files
- **Input sanitization** — All user inputs (SSID, gateway IP) are sanitized to prevent command injection
- **IP validation** — Gateway IPs are validated before being used in URLs
- **No password logging** — The orchestrator never logs the actual WiFi password

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Camera not found | Try `--camera 1` or check `cv2.VideoCapture(index)` |
| Android camera not working | Install the Termux:API app plus `pkg install termux-api`, or use `--file` |
| Cannot connect to WiFi | Run as Administrator (Windows) or with `sudo` (Linux) |
| No server found | Verify gateway IP manually; some hotspots use non-standard IPs |
| Downloads fail | Increase timeout with `--timeout 300` |
| Slow downloads | Increase workers with `--workers 5` |

## Contributing

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing`)
3. Make your changes
4. Run tests (`pytest`)
5. Commit (`git commit -m 'Add amazing feature'`)
6. Push (`git push origin feature/amazing`)
7. Open a Pull Request

## License

MIT License — see repository for details.
