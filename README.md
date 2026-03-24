# ELAN 04f3:0c7f Fingerprint Sensor -- Linux Userspace Driver

A reverse-engineered userspace driver for the ELAN capacitive fingerprint
sensor (USB ID `04f3:0c7f`) found in the Acer Swift SF314-44 and other
laptops. This sensor has no upstream Linux driver support -- it is not
covered by libfprint's existing `elanmoc` driver, which supports nearby
PIDs (`0c7d`, `0c7e`) but not `0c7f`.

There are over 100 devices with this sensor
[listed on linux-hardware.org](https://linux-hardware.org/?id=usb:04f3-0c7f),
all showing "failed" status. This project provides a working proof of
concept and documents the USB protocol for anyone working on a proper
libfprint driver.

## What this does

- Captures fingerprint images from the sensor
- Live preview of the sensor output
- Saves raw 16-bit frame data for analysis
- Documents the complete USB protocol

## What this does not do (yet)

- Fingerprint matching or authentication
- Integration with fprintd / PAM / login
- Match-on-Chip (MOC) enrolment via the sensor's built-in hardware matcher

The sensor has on-chip matching capability (the Windows driver uses it via
Windows Hello), but the MOC enrol/verify protocol has not been fully
reverse-engineered. A libfprint C driver using the MOC hardware is the
intended next step.

## Hardware

| Detail       | Value                                    |
|--------------|------------------------------------------|
| USB ID       | `04f3:0c7f`                              |
| Manufacturer | ELAN Microelectronics                    |
| Type         | Capacitive, Match-on-Chip (MOC)          |
| Image size   | 52 x 150 pixels, 16-bit (little-endian)  |
| Frame size   | 15600 bytes                              |
| Interface    | USB 2.0 Full Speed, bulk transfers       |
| Endpoints    | 0x01 (OUT), 0x82 (IN), 0x83 (STATUS)    |

### Known laptops

- Acer Swift SF314-44 (confirmed working)

If you have this sensor in a different laptop, please open an issue to
help build the compatibility list.

## Requirements

Python 3.8+ and:

```
pip install libusb1 numpy
```

Optional (for image display and enhancement):

```
pip install matplotlib opencv-python-headless
```

## Quick start

```bash
# Check your sensor is present
lsusb | grep 04f3:0c7f

# Stop fprintd if it's running (it may claim the device)
sudo systemctl stop fprintd

# Test the sensor
sudo python3 elan0c7f.py info

# Capture a fingerprint
sudo python3 elan0c7f.py capture

# Live preview
sudo python3 elan0c7f.py live
```

## Commands

### `info` -- Test sensor communication

Sends the initialisation sequence and reads a test frame. Does not require
a finger on the sensor.

```
$ sudo python3 elan0c7f.py info
ELAN Fingerprint Sensor
  USB ID:       04f3:0c7f
  Endpoints:    OUT=0x01  IN=0x82  STATUS=0x83
  Frame size:   15600 bytes
  Image:        52 x 150 pixels, 16-bit LE
  Orientation:  rotate 90 degrees anticlockwise from raw
Testing sensor communication...
  Init sequence: OK
  Sensor status: waiting for finger (sensor armed)
  Test frame:   15600 bytes, quality=0
  Pixel range:  0 - 0
  Image shape:  150 x 52 (after rotation)
  Finger:       not present (blank frame, as expected)
Sensor is working correctly.
```

### `capture [filename.png]` -- Save a fingerprint image

Waits for a finger, captures the best frame, and saves it as a PNG with
both raw and CLAHE-enhanced views. Falls back to PGM format if matplotlib
is not installed.

```
$ sudo python3 elan0c7f.py capture my_print.png
```

### `live` -- Real-time sensor preview

Opens a matplotlib window showing the sensor output in real time. Place
and remove your finger to see the image update. Press Ctrl+C to stop.

```
$ sudo python3 elan0c7f.py live
```

### `raw [filename.raw]` -- Save raw frame data

Saves the raw 15600-byte frame for offline analysis.

```
$ sudo python3 elan0c7f.py raw
```

To load the raw data in Python:

```python
import numpy as np
raw = open('fingerprint.raw', 'rb').read()
img = np.frombuffer(raw, dtype='<u2').reshape(150, 52)
img = np.rot90(img, k=1)  # correct orientation
```

## Running without sudo

Add a udev rule to grant access to your user:

```bash
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="04f3", ATTRS{idProduct}=="0c7f", MODE="0660", TAG+="uaccess"' \
  | sudo tee /etc/udev/rules.d/70-elan-fp.rules
sudo udevadm control --reload && sudo udevadm trigger
```

Then unplug and replug the laptop (or reboot) for the rule to take effect.
On some systems you may need to add your user to the `plugdev` group as well.

## USB protocol

The protocol was reverse-engineered from Windows driver analysis and USB
packet captures. All communication uses bulk transfers.

### Initialisation (ARM)

This sequence puts the sensor into capture-ready mode. The final `0x55`
response arrives only when a finger is placed on the sensor.

```
1. Flush EP83          (3x short reads to clear stale data)
2. Write 9a10          Read EP83 (discard response)
3. Write 9a10          Read EP83 (discard response)
4. Write 000b
5. Write 9a10          Read EP83 (discard response)
6. Write 4031
7. Write 403f          Read EP83 -> 0x55 = finger detected
```

If `0xca` is received instead of `0x55`, the sensor is busy. Wait 200ms
and retry the full sequence.

### Frame capture

```
1. Write 0009
2. Read 15600 bytes from EP82
```

The 15600 bytes contain 7800 uint16 little-endian pixel values, arranged
as 150 rows of 52 columns. The raw image must be rotated 90 degrees
anticlockwise to match the physical orientation of the sensor on the
laptop.

Frames can be read continuously while a finger is on the sensor. Quality
(measured as standard deviation of pixel values) is typically 2000-4000
for a good fingerprint, and near zero when the sensor is empty.

### Capture commit

```
1. Write 40ff01
```

Sent after capture to acknowledge the frame. The exact purpose is not
fully understood but mirrors what the Windows driver does.

### Match-on-Chip (not yet implemented)

The Windows driver uses a hardware matching path:

```
Write 9a10 -> Read EP83 -> 0x40 0x9a 0x10 0x00 = match
Write 000b (acknowledge)
```

This matches against templates enrolled via Windows Hello. The enrolment
protocol for the MOC has not been fully reverse-engineered.

## Project structure

```
elan0c7f.py       Main driver script (capture, live, raw, info)
README.md         This file
```

## How this was built

The protocol was reverse-engineered through:

1. USB descriptor analysis (`lsusb -v`)
2. Extracting and disassembling the Windows driver (`WbfUsbDriver.dll`)
3. USB packet capture with USBPcap/Wireshark during Windows Hello sessions
4. Iterative testing with Python/libusb1 on Linux
5. Extensive trial and error to determine image dimensions and pixel format

The image format (52x150, 16-bit LE) was confirmed by testing every
plausible factoring of the 15600-byte frame size until the output showed
recognisable fingerprint ridges.

## Contributing

If you have this sensor and can help with any of the following, please
open an issue or PR:

- Confirming the sensor works in your laptop model
- Capturing Windows Hello enrol/verify sessions with USBPcap
- Reverse-engineering the MOC enrolment protocol
- Writing a libfprint C driver for upstream inclusion

## Licence

MIT
