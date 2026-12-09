# Music on the speaker via the firmware's `notify` player (handoff, 2026-12-06)

**Status: built and working, 2026-12-06 (commits 098683e to f1562af).** Kept for its firmware facts. Open items now
live in `FAR-FIELD-PLAN.md`.

For the next Claude session and the founder. Read this first, then build only after the founder says **go**
(they agreed to this plan in principle on 2026-12-06 but ran out of credits before giving the build go).

## Where things stand
- Speaker (ESP32-S3-Korvo-2 V3.1) works over WebSocket: wake, questions, weather, LEDs. Server:
  `.venv/bin/python -m voiceloop.frontends.device_ws --with-headset` (stop `wake.py` first).
- Firmware on the board = build from commit a72f99a/f1e326e (the Linux session): echo cancellation on, the mic streams
  continuously (realtime listening), `CONFIG_WAKE_WORD_DETECTION_IN_LISTENING=y`, blue triple flash on "Jarvis".
- Server commit b73b178: music plays over the speech path (`voiceloop/frontends/device_music.py`): "tts start", Opus
  frames, "tts stop". Layered on top: "Jarvis" found in the transcript, plain radio commands without "Jarvis"
  (`music_command_level`), dimming after "Jarvis", pause on the speaker's abort, clean shutdown.
- **It does not work well.** Founder's test: half the time it doesn't hear them, music dims and drops at random, and the
  connection stays open answering room chatter ("Come on, let's go potty" was answered).

## Why (measured from the server log, 2026-12-06)
1. With echo cancellation on, the speaker streams the mic all the time, including while playing. The radio leaks in
   (levels 0.002-0.003 vs the founder's voice at 0.010-0.015), and room speech gets answered as follow-ups. Each answer
   opens a new follow-up window, so the conversation never closes.
2. The founder's commands were often clipped: "Turn it up" arrived as "up", "Stop the music" as "German"/"Terrible".
3. "Jarvis" over music: the firmware sends `abort` (reason wake_word_detected), then listens; no `listen detect`.

## Firmware facts (read from `firmware/xiaozhi-esp32`, commit 4de00ae)
- `main/application.cc` ~593: incoming audio is only played in the Speaking state ("tts start" -> Speaking,
  "tts stop" -> Listening, or Idle in manual mode).
- ~940 `HandleWakeWordDetectedEvent`: Idle -> normal wake; Notifying -> `StopNotification()` + normal wake;
  Speaking/Listening -> `AbortSpeaking(kAbortReasonWakeWordDetected)` and listen again.
- ~1213 `StartNotification`: ignored unless the state is **Idle**. While Notifying, voice processing and mic uplink are
  off; AFE wake word stays on.
- `main/notify/notify_player.cc` + `docs/notify.md`: plays a mono Ogg Opus stream from an http(s) URL; chunked
  (endless) responses work; no redirects; 5 s HTTP timeout; packet length read from the Opus TOC.
- ~609 `OnAudioChannelClosed` schedules `SetDeviceState(kDeviceStateIdle)`.
- Over WebSocket the server cannot reach an idle speaker, so stock `notify` needs MQTT. Hence the patch below.

## Other projects checked
- xinnan-tech/xiaozhi-esp32-server `plugins_func/functions/play_music.py`: plays local files down the speech (TTS)
  path, like ours. `core/handle/abortHandle.py`: abort stops everything and sends "tts stop"; no resume, no dimming.
- No xiaozhi project found that does Alexa-style dimming or streaming radio with wake-word control.

## The plan (chosen over "server only" and "MQTT")
**Firmware patch (~20 lines, new file in `firmware/patches/`, added to `build.sh`):** accept `notify` while a
conversation is open. In the `notify` handler, if the state is not Idle and the audio channel is open: store the URL as
pending and call `protocol_->CloseAudioChannel()`. In the `OnAudioChannelClosed` lambda, after
`SetDeviceState(kDeviceStateIdle)`, start the pending notification. (Unbuilt; check that nothing else moves the state
out of Notifying.)

**Server:**
1. New HTTP route on port 8765 (no firewall change), e.g. `/xiaozhi/radio/<random id>.ogg`: decode the station with PyAV,
   apply the volume, and encode mono Ogg Opus (60 ms packets) as a chunked response. Only serve ids the server issued.
2. Device player: `play()` remembers station + level; after the answer that started or changed the music, send
   `{"type": "notify", "audio_url": "http://<Mac>:8765/xiaozhi/radio/<id>.ogg"}` on the open connection.
3. "Jarvis" during music: the firmware stops it and opens a normal conversation. After the answer, resume (new level
   for louder/quieter, new station for "next"); "stop" does not resume. Remember what was playing per device.
4. Remove what b73b178 layered on: transcript wake route, plain commands without "Jarvis", dimming, pause logic, and
   music over the speech path (keep the clean-shutdown fix, packet skipping and whole-frame sending if still used).
5. Separate bug, needed either way: room chatter answered as follow-ups. Tighten the follow-up gate (closer to the
   waker's level, and/or a cap on unaddressed follow-ups). Gates only get stricter.

**Flash:** build on the Mac (`firmware/build.sh`), then on Linux copy only `build/xiaozhi.bin` and write the app
partition: `esptool --chip esp32s3 -p /dev/ttyUSB0 -b 460800 write-flash 0x20000 ~/xiaozhi.bin` (keeps Wi-Fi; app
offset from `build/flash_args`). Update `FLASH-FROM-LINUX.md`.

## Pass/fail (written before building; never loosened)
10 minutes of music at normal volume, 10 tries of "Jarvis, louder / quieter / what's playing / stop":
- PASS: >= 9/10 commands do the right thing, music resumes <= 3 s after each answer, 0 room-chatter answers.
- FAIL: move to MQTT (same `notify` player, stock firmware path; bigger: broker, UDP audio, firewall ports).
Unknown going in: whether the Korvo-2's echo cancellation hears "Jarvis" over its own music.

## Other open items (not part of this plan)
- Weather "fix 1": founder never confirmed the approach (home sensor answers "now"; fetch the forecast for
  high/low/later questions via a router field). Ask before building.
- Whisper's "Thank you." from near-silence was answered ("Not at all.") at level 0.003. Possible tightening; ask first.
- Volume of the normal voice: the firmware has `self.audio_speaker.set_volume` (MCP) and saves `output_volume`; unbuilt.
- Always: follow `CLAUDE.md` in the repo root before every push (public repo: noreply email, pre-push hook installed via `sh tools/install_hooks.sh`, never `--no-verify`); `config.toml` and the built image are never committed.
