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
**USB power** port (5 V / 2 A charger). Measured (founder, 2026-12-04): the UART port alone does NOT power it. Connect both.

## LED test after flashing (report what you see)
- Boot: red steady, then blue fast blink while connecting, then off at idle.
- Say "Jarvis": blue steady while listening; blue blink after you stop talking (thinking); blue steady while it speaks;
  off afterwards.
- Stop the VoiceLoop server on the Mac and wake the speaker: red blink = server unreachable; clears on the next good connection.
- Also note: does wake word hear you, any misses or false triggers, and does a timer set on the speaker ring there or on the Mac.

## Rules for Claude on the Linux box
Flash and report only. Do not change the wake word, add alerts, or build the parked ideas without an explicit go
(see the memory note "VoiceLoop: speaker first, then alerts"). Follow `CLAUDE.md` in the repo root before any push to this public repo: noreply git email, `sh tools/install_hooks.sh` once per clone, never `--no-verify`.

## Learned 2026-12-06 (first flash from Linux)
- **Building on Linux works** with ESP-IDF v6.1, but under **Python 3.13**, not 3.15 (a package has no 3.15 wheel and needs gcc).
  Put a `python3` -> `python3.13` symlink dir first on PATH (`~/esp/py313bin`). On a 7.6 GB box limit ninja to `-j2` (a
  `ninja` wrapper in the same dir) or the build is OOM-killed (exit 137).
- **Flashing `merged-binary.bin` wipes the saved Wi-Fi** (it spans the settings area between the partition table and
  `otadata`, filling it with 0xFF). First flash: fine. To keep the Wi-Fi on later flashes, write only the app:
  `esptool --chip esp32s3 -p /dev/ttyUSB0 -b 460800 write-flash 0x20000 build/xiaozhi.bin` (add
  `0x800000 build/generated_assets.bin` if the sound/asset files changed). Measured 2026-12-06: the saved Wi-Fi survived this.
- **Hidden (non-advertised) networks** were not supported by the stock firmware: it matches scan results by name and a
  hidden network never appears. `patches/components/hidden-ssid.patch` falls back to connecting by name. Measured: joined a
  hidden network and got an IP in about 7 s. In the setup page, tap the network-name field and type it.
- **Spoken start-up messages**: `voice/*.ogg` (Kokoro `af_heart`, Opus-in-OGG 48 kHz mono) are copied in by `build.sh`;
  `patches/voiceloop-announce.patch` plays "Jarvis is online." when the config request to the Mac succeeds, and "I can't reach
  the server." on the first failed attempt. Measured: the online message plays after boot. The failure message is untested.
- The speaker joins Wi-Fi first and only opens its WebSocket to the Mac at the first "Jarvis"; at boot the Mac sees only the
  config request (log: `[device ...: sent its config]`).
- **Mic gain**: `patches/voiceloop-mic-gain.patch` raises the ES7210 input gain from the stock 30 dB to 36 dB (one mic
  channel; AGC and noise suppression are off). Result (founder, 2026-12-06): wake-word range improved "dramatically" (before: only within a few feet).
  Not measured with numbers or checked for false triggers.

## Music firmware, 2026-12-06 (build and flash on Linux; nothing is built on the Mac for this)
New patch `patches/voiceloop-notify-in-conversation.patch`: the speaker accepts a `notify` while a conversation is open
(it remembers the URL, closes the conversation, then plays the stream). Compiled once on the Mac to check it; **not flashed**.
1. Copy the repo's current `firmware/` (the new patch is picked up by `build.sh` automatically), run `firmware/build.sh`.
2. Flash only the app, which keeps the Wi-Fi: `esptool --chip esp32s3 -p /dev/ttyUSB0 -b 460800 write-flash 0x20000 build/xiaozhi.bin`
3. On the Mac, restart the server. Test (pass/fail in NEXT-MUSIC-PLAN.md): say "Jarvis, play 80s music"; the answer is
   spoken, then the music starts about a second later. "Jarvis, louder / quieter / what's playing / stop".

## One-breath commands, 2026-12-07 (built and flashed on Linux, app only)
Three patches, all measured on the speaker's serial log (transcripts are logged as `>> ...`):
- `patches/voiceloop-quiet-notify.patch`: no water-drop chime before a music stream (also after "louder"/"quieter"/station
  changes, which each start a new stream). Founder: confirmed gone.
- `patches/voiceloop-wake-preroll.patch`: after "Jarvis" the stock firmware stopped the mic feed and reset the front end
  until the conversation opened, so speech in that gap was dropped (`afe_audio_engine.cc` UpdateActiveState /
  ApplyPendingReset). Now the front end keeps running, holds up to 3 s (PSRAM), and sends it first; the 120 ms input pause
  is skipped; echo cancellation stays on through the hand-over (it was switched off and back on, and re-adapted on the
  first second of the command). Pre-roll is drained one frame per fetch (the encode queue holds 2 and drops the oldest).
  Log line: `Pre-roll: N ms sent ahead of live audio` (32-160 ms seen).
- `patches/voiceloop-silent-wake.patch`: no water-drop chime after "Jarvis"; the blue LED is the only cue. Echo
  suppression gated speech said over the chime.
Measured first tries (fresh wake, one breath, "Jarvis turn on/off the kitchen lights"):
baseline 1/4; pre-roll + chime 1/6; + no chime 1/5 (words arrived but misheard); + echo cancellation kept on **5/7 exact**
(one more with "Turn" clipped). Follow-ups inside a conversation were exact throughout. Not yet the counted 10.
Flash at 460800 baud: a 921600 attempt failed with a serial error.
Rollback images on the Linux box: `~/xiaozhi-silent-wake.bin` (before the AEC change), `~/xiaozhi-preroll.bin`,
`~/xiaozhi-quiet-notify.bin`, `~/xiaozhi-music-buffer.bin`.

## Diagnostics and pre-wake, 2026-12-07 evening (built on Linux)
- `patches/voiceloop-x-channel-log.patch` (logging only, flashed ~19:55): `Wake channel: N of M` at each wake and
  `Output channel: N` when listening starts or the channel changes. Measured: channel 2 on all 10 wakes, never switched
  mid-command, so "wrong BSS channel" is ruled out for that run. `volume` reads 0.0 dB (not filled in this AFE mode).
- `patches/voiceloop-x2-diagnostics.patch` (logging only): `Notify received in state S, channel open/closed, player
  busy/free` for every notify, a reason on "Ignoring notify ... busy", and `reset_reason` in the startup report.
- `patches/voiceloop-y-prewake.patch`: keeps the last 0.5 s of front-end output before the wake word fires and sends it
  ahead of the pre-roll (not when a conversation is already open: that audio was sent live). Reason: with one-breath
  commands "turn"/"stop" is already being said when WakeNet fires, and was lost (3 of 8 fresh wakes on 2026-12-07,
  same hand-over timing as the good ones). Log: `Pre-wake: N ms kept from before the detection`. **Built, not yet
  flashed or measured.** Watch for the end of "Jarvis" in transcripts. Rollback: `~/xiaozhi-channel-log.bin`.
