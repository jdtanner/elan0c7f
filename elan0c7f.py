#!/usr/bin/env python3
"""
elan0c7f.py -- Userspace driver for the ELAN 04f3:0c7f fingerprint sensor

Reverse-engineered USB protocol for the ELAN capacitive fingerprint sensor
found in Acer Swift SF314-44 and similar laptops. This sensor has no
upstream Linux driver support as of 2026.

Sensor details:
  - USB ID:     04f3:0c7f
  - Image:      52 x 150 pixels, 16-bit little-endian (15600 bytes per frame)
  - Interface:  USB bulk transfers on endpoints 0x01 (OUT), 0x82 (IN), 0x83 (STATUS)
  - Protocol:   Proprietary command/response (documented below)

Protocol summary:
  ARM (prepare for capture):
    Flush EP83 (3x short reads to clear stale data)
    Write 9a10 -> Read EP83 (discard)
    Write 9a10 -> Read EP83 (discard)
    Write 000b
    Write 9a10 -> Read EP83 (discard)
    Write 4031
    Write 403f -> Read EP83 -> 0x55 means finger detected (sensor ready)
    Note: 0x55 arrives only when a finger is placed on the sensor.
    If 0xca received, sensor is busy -- retry the sequence once.

  CAPTURE (read one frame):
    Write 0009 -> Read 15600 bytes from EP82
    Decode as 7800 uint16-LE pixels, reshape to 150 rows x 52 columns.
    Rotate 90 degrees anticlockwise for correct orientation.

  COMMIT (after capture):
    Write 40ff01

Usage:
  sudo python3 elan0c7f.py capture [filename.png]   Save a single fingerprint image
  sudo python3 elan0c7f.py live                      Live preview (requires matplotlib)
  sudo python3 elan0c7f.py raw [filename.raw]        Save raw 16-bit frame data
  sudo python3 elan0c7f.py info                      Show sensor and USB info

Requirements:
  pip install libusb1 numpy
  pip install matplotlib   (optional, for capture/live display)
  pip install opencv-python-headless   (optional, for enhanced output)

To run without sudo, add a udev rule:
  echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="04f3", ATTRS{idProduct}=="0c7f", MODE="0660", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/70-elan-fp.rules
  sudo udevadm control --reload && sudo udevadm trigger

License: MIT
"""

import usb1
import numpy as np
import time
import sys
from pathlib import Path

# -- Constants ----------------------------------------------------------------

VID, PID     = 0x04f3, 0x0c7f
EP_OUT       = 0x01       # Bulk OUT -- commands to sensor
EP_IN        = 0x82       # Bulk IN  -- image data
EP_STATUS    = 0x83       # Bulk IN  -- status/response
FRAME_SIZE   = 15600      # Bytes per frame
IMG_W        = 52         # Sensor columns
IMG_H        = 150        # Sensor rows
TIMEOUT      = 3000       # USB timeout (ms)
RESP_READY   = b'\x55'    # Sensor ready response

# -- USB Helpers --------------------------------------------------------------

def open_device(ctx):
    """Find, open, and claim the fingerprint sensor."""
    dev = ctx.getByVendorIDAndProductID(VID, PID)
    if dev is None:
        print("Error: ELAN fingerprint sensor (04f3:0c7f) not found.")
        print()
        print("Check that:")
        print("  - The device is present:  lsusb | grep 04f3")
        print("  - fprintd isn't claiming it:  sudo systemctl stop fprintd")
        print("  - You have permission:  run with sudo or add a udev rule")
        sys.exit(1)
    h = dev.open()
    if h.kernelDriverActive(0):
        h.detachKernelDriver(0)
    h.claimInterface(0)
    return h

def write_cmd(h, hexstr):
    """Send a command to the sensor (EP_OUT)."""
    h.bulkWrite(EP_OUT, bytes.fromhex(hexstr), timeout=TIMEOUT)

def read_status(h, timeout=1000):
    """Read a status response from the sensor (EP_STATUS). Returns bytes or empty."""
    try:
        return bytes(h.bulkRead(EP_STATUS, 64, timeout=timeout))
    except usb1.USBErrorTimeout:
        return b''

def init_sensor(h):
    """
    Send the initialisation sequence to prepare the sensor.

    This puts the sensor into capture-ready mode. After this, the sensor
    will signal 0x55 on EP_STATUS when a finger is placed on it.

    Does NOT wait for a finger -- returns immediately.
    """
    # Flush any stale data from the status endpoint
    for _ in range(3):
        read_status(h, timeout=100)

    def _send_init():
        write_cmd(h, '9a10'); read_status(h)
        write_cmd(h, '9a10'); read_status(h)
        write_cmd(h, '000b')
        write_cmd(h, '9a10'); read_status(h)
        write_cmd(h, '4031')
        write_cmd(h, '403f')

    _send_init()

    # Check if the sensor responds immediately (finger already on sensor)
    resp = read_status(h, timeout=500)
    if resp[:1] == b'\xca':
        # Sensor busy -- retry init
        time.sleep(0.2)
        _send_init()
        resp = read_status(h, timeout=500)

    # Return whether the sensor is already ready (finger present)
    return resp[:1] == RESP_READY

def wait_for_finger(h, timeout_secs=15):
    """
    Wait for a finger to be placed on the sensor.

    After init_sensor(), the sensor signals 0x55 when it detects a finger.
    This function polls EP_STATUS until that signal arrives or timeout.

    Returns True if finger detected, False on timeout.
    """
    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        resp = read_status(h, timeout=1000)
        if resp[:1] == RESP_READY:
            return True
    return False

def arm(h):
    """
    Initialise the sensor and wait for a finger to be placed on it.

    Combines init_sensor() + wait_for_finger(). Blocks until the sensor
    detects a finger or the timeout expires.
    """
    already_ready = init_sensor(h)
    if already_ready:
        return
    if not wait_for_finger(h, timeout_secs=15):
        raise RuntimeError(
            "Sensor timed out waiting for finger. "
            "Place your finger on the sensor before the timeout."
        )

def read_frame(h):
    """Capture a single raw frame (15600 bytes) from the sensor."""
    write_cmd(h, '0009')
    return bytes(h.bulkRead(EP_IN, FRAME_SIZE, timeout=TIMEOUT))

# -- Image Processing ---------------------------------------------------------

def frame_to_image(raw):
    """
    Convert a raw 15600-byte frame to a correctly oriented numpy array.

    The sensor outputs 7800 uint16-LE pixels in a 150x52 arrangement.
    The physical sensor is oriented sideways relative to the finger swipe
    direction, so we rotate 90 degrees anticlockwise to produce a 52x150 image
    with the fingertip at the top.
    """
    img = np.frombuffer(raw, dtype='<u2').reshape((IMG_H, IMG_W))
    return np.rot90(img, k=1)  # 90 degrees anticlockwise

def frame_quality(img):
    """
    Estimate image quality as the standard deviation of pixel values.

    An empty sensor (no finger) returns near-zero values with very low
    variance. A finger on the sensor produces a range of values from
    ridge/valley contrast, giving a high standard deviation.

    Typical values:
      No finger:  < 50
      Finger:     > 500 (often 2000-4000)
    """
    return float(np.std(img.astype(np.float32)))

def normalise_to_8bit(img):
    """
    Convert a 16-bit sensor image to 8-bit for display/saving.

    Uses percentile clipping to handle hot pixels and maximise contrast.
    """
    img_f = img.astype(np.float32)
    p1, p99 = np.percentile(img_f, (1, 99))
    img_f = np.clip(img_f, p1, p99)
    return np.uint8(255 * (img_f - p1) / (p99 - p1 + 1e-6))

def enhance(img_8u):
    """
    Apply CLAHE contrast enhancement to an 8-bit image.

    This dramatically improves ridge visibility. Requires OpenCV.
    Falls back to the unenhanced image if OpenCV is not available.
    """
    try:
        import cv2
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(4, 8))
        return clahe.apply(img_8u)
    except ImportError:
        return img_8u

# -- Commands -----------------------------------------------------------------

def cmd_capture(h, filename='fingerprint.png'):
    """Capture the best frame and save as PNG."""
    print("Place your finger on the sensor...")
    arm(h)
    print("  Finger detected, capturing...")

    best_img, best_q = None, 0.0

    # Read frames and keep the best quality one
    for _ in range(30):
        raw = read_frame(h)
        img = frame_to_image(raw)
        q = frame_quality(img)

        if q > best_q:
            best_q = q
            best_img = img.copy()

    if best_img is None or best_q < 100:
        print("  No finger detected. Saving best available frame.")
        if best_img is None:
            print("  ERROR: No frames captured at all.")
            return

    # Send capture commit
    h.bulkWrite(EP_OUT, bytes([0x40, 0xff, 0x01]), timeout=TIMEOUT)

    img_8u = normalise_to_8bit(best_img)
    img_enhanced = enhance(img_8u)

    print(f"  Image quality: {best_q:.0f}")
    print(f"  Image size:    {img_enhanced.shape[1]} x {img_enhanced.shape[0]} pixels")

    try:
        import matplotlib
        matplotlib.use('Agg')  # Non-interactive backend
        import matplotlib.pyplot as plt

        fig, axes = plt.subplots(1, 2, figsize=(8, 4))

        axes[0].imshow(img_8u, cmap='gray')
        axes[0].set_title('Raw (normalised)')
        axes[0].axis('off')

        axes[1].imshow(img_enhanced, cmap='gray')
        axes[1].set_title('Enhanced (CLAHE)')
        axes[1].axis('off')

        plt.suptitle(f'ELAN 04f3:0c7f -- quality={best_q:.0f}')
        plt.tight_layout()
        plt.savefig(filename, dpi=150, bbox_inches='tight')
        print(f"  Saved: {filename}")
    except ImportError:
        # Fallback: save as PGM (no dependencies needed)
        pgm_name = Path(filename).with_suffix('.pgm')
        h_img, w_img = img_8u.shape
        with open(pgm_name, 'wb') as f:
            f.write(f'P5\n{w_img} {h_img}\n255\n'.encode())
            f.write(img_8u.tobytes())
        print(f"  Saved: {pgm_name} (matplotlib not available, saved as PGM)")

def cmd_live(h):
    """Live preview of the sensor output. Requires matplotlib."""
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print("Error: matplotlib is required for live preview.")
        print("  Install: pip install matplotlib")
        return

    print("Live preview -- place finger on sensor. Ctrl+C to stop.")
    print("  Waiting for finger...", end='', flush=True)
    arm(h)
    print(" ready.")

    plt.ion()
    fig, ax = plt.subplots(figsize=(4, 3))
    img_display = None
    was_finger = False

    try:
        while True:
            raw = read_frame(h)
            img = frame_to_image(raw)
            q = frame_quality(img)
            img_8u = normalise_to_8bit(img)
            img_show = enhance(img_8u)

            is_finger = q > 100

            if img_display is None:
                img_display = ax.imshow(img_show, cmap='gray')
                ax.axis('off')
            else:
                img_display.set_data(img_show)

            ax.set_title(f'Quality: {q:.0f}  {"[FINGER]" if is_finger else "[empty]"}')
            fig.canvas.draw_idle()
            fig.canvas.flush_events()
            plt.pause(0.05)

            # If finger was lifted, re-arm for the next touch
            if was_finger and not is_finger:
                init_sensor(h)
                # Short wait -- don't block the display loop
                resp = read_status(h, timeout=200)
            was_finger = is_finger

    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        plt.close()

def cmd_raw(h, filename='fingerprint.raw'):
    """Save raw 16-bit frame data for analysis."""
    print("Place your finger on the sensor...")
    arm(h)
    print("  Capturing raw frame...")

    best_raw, best_q = None, 0.0
    for _ in range(30):
        raw = read_frame(h)
        img = frame_to_image(raw)
        q = frame_quality(img)
        if q > best_q:
            best_q = q
            best_raw = raw

    if best_raw:
        with open(filename, 'wb') as f:
            f.write(best_raw)
        print(f"  Saved: {filename} ({len(best_raw)} bytes, quality={best_q:.0f})")
        print(f"  To load: np.frombuffer(open('{filename}','rb').read(), dtype='<u2').reshape(150,52)")
        print(f"  Rotate:  np.rot90(img, k=1)  # 90 degrees anticlockwise for correct orientation")
    else:
        print("  ERROR: No frames captured.")

def cmd_info(h):
    """Show sensor and connection info."""
    print("ELAN Fingerprint Sensor")
    print(f"  USB ID:       {VID:04x}:{PID:04x}")
    print(f"  Endpoints:    OUT=0x{EP_OUT:02x}  IN=0x{EP_IN:02x}  STATUS=0x{EP_STATUS:02x}")
    print(f"  Frame size:   {FRAME_SIZE} bytes")
    print(f"  Image:        {IMG_W} x {IMG_H} pixels, 16-bit LE")
    print(f"  Orientation:  rotate 90 degrees anticlockwise from raw")
    print()

    print("Testing sensor communication...")
    already_ready = init_sensor(h)
    print(f"  Init sequence: OK")

    if already_ready:
        print("  Sensor status: finger already on sensor")
    else:
        print("  Sensor status: waiting for finger (sensor armed)")

    # Try to read a frame regardless (will be blank if no finger)
    raw = read_frame(h)
    img = frame_to_image(raw)
    q = frame_quality(img)
    print(f"  Test frame:   {len(raw)} bytes, quality={q:.0f}")
    print(f"  Pixel range:  {img.min()} - {img.max()}")
    print(f"  Image shape:  {img.shape[1]} x {img.shape[0]} (after rotation)")

    if q > 100:
        print("  Finger:       detected")
    else:
        print("  Finger:       not present (blank frame, as expected)")

    print()
    print("Sensor is working correctly.")

# -- CLI -----------------------------------------------------------------------

def main():
    args = sys.argv[1:]

    if not args or args[0] in ('-h', '--help', 'help'):
        print("elan0c7f.py -- ELAN 04f3:0c7f fingerprint sensor tool")
        print()
        print("Commands:")
        print("  capture [file.png]   Capture a fingerprint image")
        print("  live                 Live sensor preview")
        print("  raw [file.raw]       Save raw 16-bit frame")
        print("  info                 Show sensor info and test connection")
        print()
        print("Examples:")
        print("  sudo python3 elan0c7f.py capture")
        print("  sudo python3 elan0c7f.py capture my_print.png")
        print("  sudo python3 elan0c7f.py live")
        print("  sudo python3 elan0c7f.py info")
        return

    cmd = args[0]

    with usb1.USBContext() as ctx:
        h = open_device(ctx)
        try:
            if cmd == 'capture':
                cmd_capture(h, args[1] if len(args) > 1 else 'fingerprint.png')
            elif cmd == 'live':
                cmd_live(h)
            elif cmd == 'raw':
                cmd_raw(h, args[1] if len(args) > 1 else 'fingerprint.raw')
            elif cmd == 'info':
                cmd_info(h)
            else:
                print(f"Unknown command: {cmd}")
                print("Run with --help for usage.")
        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            h.releaseInterface(0)
            try:
                h.attachKernelDriver(0)
            except Exception:
                pass

if __name__ == '__main__':
    main()
