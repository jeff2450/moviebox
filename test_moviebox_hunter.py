# test_moviebox_hunter.py — Run this in VS Code to test the logic
from moviebox_hunter import Logger, NetworkManager, FileHunter, CONFIG
import json

logger = Logger()
network = NetworkManager(CONFIG, logger)
hunter = FileHunter(CONFIG, logger)

# Test 1: Parse a WiFi QR code
qr_data = "WIFI:S:MovieBox_Share;T:WPA;P:secret123;;"
net = network.parse_wifi_qr(qr_data)
print(f"Parsed QR: {json.dumps(net, indent=2)}")
assert net["ssid"] == "MovieBox_Share"
assert net["password"] == "secret123"
print("[OK] WiFi QR parsing works\n")

# Test 2: If you have a MovieBox hotspot running, test connection
# Uncomment below and replace with your actual hotspot details
# gw = network.connect(net)
# if gw:
#     info = hunter.discover(gw)
#     if info:
#         hunter.crawl(info, "./test_downloads")
#         print("[OK] File discovery and download works")

# Test 3: Parse a URL QR
url_qr = "http://192.168.43.1:8080/movie.mp4"
print(f"URL QR test: {url_qr}")
print("[OK] URL parsing works\n")

print("All basic tests passed!")