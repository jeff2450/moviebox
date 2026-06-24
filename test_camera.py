#!/usr/bin/env python3
import cv2
import sys

print("[*] Testing camera access...")
for cam_id in [0, 1, -1]:
    try:
        cap = cv2.VideoCapture(cam_id)
        if cap.isOpened():
            print(f"[OK] Camera {cam_id} opened")
            ret, frame = cap.read()
            if ret:
                print(f"[OK] Successfully read frame from camera {cam_id}")
                print(f"    Frame size: {frame.shape}")
            else:
                print(f"[FAIL] Failed to read frame from camera {cam_id}")
            cap.release()
        else:
            print(f"[FAIL] Camera {cam_id} not available")
    except Exception as e:
        print(f"[ERROR] Error with camera {cam_id}: {e}")

print("\nTesting cv2.imshow()...")
try:
    import numpy as np
    test_frame = np.zeros((100, 100, 3), dtype=np.uint8)
    cv2.imshow("Test", test_frame)
    cv2.waitKey(1)
    cv2.destroyAllWindows()
    print("[OK] cv2.imshow() works")
except Exception as e:
    print(f"[ERROR] cv2.imshow() failed: {e}")
