# Later: hearing from across the room (two microphones), and other open speaker items

Written 2026-12-06. **Status (2026-12-06, late):** go given. Server metrics on (`data/speaker_metrics.jsonl`, no audio;
commit cc36163). Patch `patches/voiceloop-two-mics.patch` written, not built: it applies cleanly after the other
patches on fresh stock v2.6.0. Schematic (sheet 4) confirms: mic U23 -> ES7210 MIC1, mic U31 -> MIC2, echo reference
(DAC_AOUTLP/N) -> MIC3. TDM slots arrive MIC1, MIC3, MIC2; the patch reorders them to mic, mic, reference. The serial log
shows `AFE input MMR, mode .., se_init ..` at boot. Next: a baseline day of normal use on the current firmware (a518984),
then the Linux box saves `xiaozhi.bin`, builds with the patch and flashes, then a day on two mics, then compare.

**Result (2026-12-06, ~19:56): two-mic build flashed and KEPT.** Boot: `AFE input MMR`, 2 microphones + 1 playback,
SE(BSS) on both pipelines. Baseline on one mic (a518984): 4/5 commands clean, and the only quiet try (level 0.003)
failed. Two mics, from all over the room: 8/9 clean. 6/7 quiet tries (level 0.0022-0.0037) were heard exactly, at
confidence -0.36 to -0.43. "Jarvis" over music works. Still open for a full PASS: a counted 10 tries at ~10 ft (need 9).
Rollback image: `~/xiaozhi-a518984.bin` on the Linux box.

## Goal
Commands should work from several feet away, up to about 10 ft, like the founder's Alexa, without leaning in.

## What we know (2026-12-06)
- **Board:** ESP32-S3-Korvo-2 V3.1 has **two** microphones (left and right) on an ES7210 ADC. The echo reference is
  on ES7210 MIC3. Board guide:
  https://docs.espressif.com/projects/esp-adf/en/latest/multimedia-boards/dev-boards/user-guide-esp32-s3-korvo-2.html
  Schematic: https://dl.espressif.com/dl/schematics/SCH_ESP32-S3-Korvo-2_V3.1.2_20240116.pdf
- **The firmware uses one of them.** `main/audio/codecs/box_audio_codec.cc` records all four ES7210 slots, but it reports
  `input_channels_ = 2` (one mic plus the reference), so the speech front end runs `MR`. Front end
  (`main/audio/engines/afe_audio_engine.cc`): `AFE_MODE_LOW_COST`, echo suppression `AEC_NLP_LEVEL_VERYAGGR`, AGC off,
  noise suppression off. Mic gain is already 36 of 37.5 dB (`patches/voiceloop-mic-gain.patch`).
- **Upstream already has an experimental two-mic path.** `main/audio/README.md` says multi-mic input is available for
  developer experiments, and the front end derives `MMR` from the codec's counts. The ESP32-S3-Box-Lite codec
  (`main/boards/espressif/esp32-s3-box-lite/box_audio_codec_lite.cc`) takes `microphone_channels` (1 or 2, default 1).
  Upstream says it is not validated: check capture, wake word, interruption, reconnect and echo cancellation per board.
- **Measured on the real speaker** (clips, 2026-12-06): on top of the founder's NUC, the noise floor was ~0.002, with
  54/120 Hz hum and 1.1/1.5 kHz tones. Moved off the NUC, it was ~0.001, and voice-to-noise went from 4–7× to 8–22×.
  Clear speech at ~4 ft arrives at about 0.005–0.013. Whisper does well above ~0.006 and fails near 0.003 (further away).

## Plan
1. **Docs check (Claude):** in Espressif's ESP-SR AFE documentation, find which mode actually uses two mics
   (beamforming or BSS): `LOW_COST` or only `HIGH_PERF`, and its CPU and PSRAM cost on the ESP32-S3.
2. **Patch (Claude):** `patches/voiceloop-two-mics.patch` gives `BoxAudioCodec` a `microphone_channels` parameter
   (default 1, as Box-Lite does, so other boards are unchanged), and only the Korvo-2 board passes 2. If the docs say so,
   also set the front-end mode for this board. Never compiled on the Mac: the Linux box builds.
3. **Baseline (founder), on the current build:** 10 tries each at 4, 7 and 10 ft. "Jarvis", wait for the water-drop
   sound, then "turn on/off the kitchen lights". Clip recording is on (`VOICELOOP_SAVE_CLIPS=data/clips`): ask first, and
   delete the clips afterwards.
4. **Flash (Linux box):** first save the current `build/xiaozhi.bin` (firmware `a518984`). Then build with the patch and
   flash the app only (`write-flash 0x20000`).
5. **Same test on the new build**, then a day or two of normal use.
6. **Then one change per build, each measured the same way,** only if still short: gentler echo suppression
   (`AEC_NLP_LEVEL` below VERYAGGR), then AGC on.
7. **Undo:** reflash the saved `xiaozhi.bin` (under a minute, keeps Wi-Fi), then delete the patch file.

## Pass/fail (written before building; never loosened)
- PASS: 9/10 or better at 10 ft, with no loss at 4 ft, and "Jarvis" still detected over music.
- KEEP but continue: clearly better than the baseline at 7 and 10 ft (e.g. +3 or more out of 10), not yet 9/10.
- REVERT: no better than the baseline, or worse at 4 ft, or wake word, echo cancellation or music hand-off break.
Expectation: two mics are not Alexa's seven. Expect a modest gain, not Alexa-level range.

## Other open speaker items (not part of this plan; ask before each)
- **"On the kitchen light" (start clipped) was answered with the state, not acted on.** Proposed: an instruction to
  the model that a short on/off phrase plus a device means switch it, measured on a few phrases before keeping it.
- **Timers and weather alerts on the speaker.** An idle speaker can't be reached over WebSocket, so timers ring on the
  Mac. Options: full MQTT (broker, UDP audio; rewrites the conversation path) or a small alert-only channel (MQTT only
  for notify, or an idle WebSocket). Plan first; the founder picks the alert rules (which alerts, quiet hours, NWS API).
- **Batch with the next firmware build (founder, 2026-12-06):** no water-drop sound when a stream starts.
  `StartNotification()` in `main/application.cc` plays `OGG_POPUP` before every notify stream (after "Playing ...",
  and every time music resumes). Skip only that call; keep the drop after "Jarvis" (the cue to speak).
- **Red idle blink (2026-12-06, after a server restart):** `HasError()` set by a failed send
  (`websocket_protocol.cc` SendText -> SERVER_ERROR). It cleared on each connect and came back after each conversation;
  a board reboot cleared it. If it returns in normal use: capture "Failed to send text" from the serial log, then fix
  the close on the server or skip the error on an intentional close (batch with the next firmware build).
- **Voice volume**, one volume for voice and music that persists (firmware `set_volume` over MCP; saved in NVS).
  Designed, not built.
- **Usage now:** "Jarvis", wait for the water-drop sound to end, then speak. Keep the speaker away from computers and fans.
