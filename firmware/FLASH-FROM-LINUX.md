# Flash the speaker from a Linux machine (instructions for Claude and the founder)

Why: the Mac mini has no USB-A port and the founder's cable is micro-USB to USB-A. The Korvo-2 (V3.1) only needs a data
cable to its **USB-to-UART** port (CP2102N, shows up as `/dev/ttyUSB0`). The Mac stays the server; Linux only flashes.

## What is already done (on the Mac)
- The LED firmware (`patches/korvo2-leds.patch`: blue = listening/speaking, blue blink = thinking, red blink = server
  unreachable) is **built but not yet flashed**. Build output on the Mac: `firmware/xiaozhi-esp32/build/merged-binary.bin`
  (single image, flash at offset 0x0).
- That binary has the Mac's address baked in (`CONFIG_OTA_URL`), so it is git-ignored and **never committed**.

## Easiest path: flash the finished image (no ESP-IDF needed on Linux)
1. Copy the image from the Mac, e.g. `scp <mac>:~/Projects/VoiceLoop/firmware/xiaozhi-esp32/build/merged-binary.bin ~/`
2. `pip install esptool` (or `pipx install esptool`).
3. Plug the micro-USB cable into the board's **UART** port. Check `ls /dev/ttyUSB*`. If nothing shows, try another
   cable (charge-only cables are common). If permission is denied: `sudo usermod -aG dialout $USER`, then log in again.
4. First time on this board, wipe it (clears any saved server address), then flash:
   ```
   esptool --chip esp32s3 -p /dev/ttyUSB0 erase-flash
   esptool --chip esp32s3 -p /dev/ttyUSB0 -b 460800 write-flash 0x0 ~/merged-binary.bin
   ```
   (older esptool: `esptool.py`, `write_flash`). Press the board's reset button afterwards.
5. Log: `python3 -m serial.tools.miniterm /dev/ttyUSB0 115200` (Ctrl+] quits).
6. Wi-Fi setup: the speaker opens a hotspot on first boot; join it from a phone and pick the 2.4 GHz network.
7. The speaker's MAC is already in `device_ids` in the Mac's `config.toml` (git-ignored, never commit it). On the Mac,
   stop `wake.py`, then run `.venv/bin/python -m voiceloop.frontends.device_ws --with-headset`. The speaker needs TCP
   8765 to the Mac (any source port).

## If the image is missing or stale: build on Linux
Needs ESP-IDF `release/v6.1` in `~/esp/esp-idf` (~5.5 GB), then `firmware/local.env` with
`OTA_URL=http://<Mac IP>:8765/xiaozhi/ota/`, `firmware/build.sh`, then `ERASE=1 firmware/flash.sh`.
`flash.sh` finds `/dev/ttyUSB*`-style ports on macOS names only; on Linux run `PORT=/dev/ttyUSB0 ERASE=1 firmware/flash.sh`.

## Power
The board can run from the UART cable alone for flashing and the LED test. For loud playback add a second cable to the
**USB power** port (5 V / 2 A charger). Unverified whether the UART port alone powers it: if it does not boot, use both.

## LED test after flashing (report what you see)
- Boot: red steady, then blue fast blink while connecting, then off at idle.
- Say "Jarvis": blue steady while listening; blue blink after you stop talking (thinking); blue steady while it speaks;
  off afterwards.
- Stop the VoiceLoop server on the Mac and wake the speaker: red blink = server unreachable; clears on the next good connection.
- Also note: does wake word hear you, any misses or false triggers, and does a timer set on the speaker ring there or on the Mac.

## Rules for Claude on the Linux box
Flash and report only. Do not change the wake word, add alerts, or build the parked ideas without an explicit go
(see the memory note "VoiceLoop: speaker first, then alerts"). Run the privacy scan before any push to the public repo.
