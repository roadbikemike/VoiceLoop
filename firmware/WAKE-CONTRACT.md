# Wake contract between the speaker and the server (DRAFT for review)

Drafted 2026-12-07 by the Mac session for Mike and the Linux session to review. **Nothing is built from this yet.**
Agree it first (both sessions + Mike), then build both sides together, test once, then delete the server heuristics
listed at the end.

## Status (2026-12-08)
**Server side built and tested (inert until the speaker sends `wake_contract` in `hello`).** `device_ws.py`: stream
positions in the segmenter; `wake` and `audio_gap` messages; a clip that ends before `detect_at_ms` + 0.2 s is the wake
word and never goes to Whisper; the clip that holds the detection is transcribed with word timestamps
(`STT.transcribe_words`), leading wake-looking words that end inside the window are dropped
(`listening.strip_wake_by_position`), then the exact-text `strip_wake` runs as a safety net; a `wake` message lets the
wake word interrupt an answer. Without the contract, today's text path is unchanged. 662 tests pass.
Measured cost (synthetic clips, Mac): word timestamps +0.26 s median on the one clip per wake (0.29 s -> 0.55 s,
p90 0.94 s). Whisper's word times are loose (about +-0.2 s), hence the window tolerance and the exact-text fallback.
**Firmware side: not built.** Waiting for the Linux patch (see "Firmware work" below), then the pre-registered test.

## Why
The speaker and the server each guess what the other is doing at a wake. The firmware changed a lot in two days (no
chime, no "detect" message, pre-roll, a 0.5 s pre-wake buffer in testing). The server still finds where "Jarvis" ends
by reading Whisper's text ("Jervis", "Arvis", "Perfect.", "vis") and by rules tuned to older firmware. Each change on
one side breaks an assumption on the other. Examples from 2026-12-07:
- After a short pause, the tail of "Jarvis" arrived as its own clip, Whisper read it as "Perfect.", it was answered,
  and the real command ("Turn on the kitchen lights.", confidence -0.36) was dropped as talking over the answer.
- The server's "a lone short word right after waking is the wake word" rule only runs after a `listen: detect`
  message, which this firmware no longer sends (`CONFIG_SEND_WAKE_WORD_DATA=n`), so it never runs.
- With the pre-wake buffer, fragments like "Vis, stop." are not stripped (checked against `strip_wake`).

The speaker knows exactly when it detected the wake word and how much audio it sends from before that. If it says so,
the server can cut by position instead of guessing from text.

## Today (as built)
- Speaker: after WakeNet fires, opens the WebSocket, sends `hello`, then Opus frames (16 kHz mono, 60 ms): pre-roll
  from the detection (0-160 ms measured), then live audio. Build (a) adds ~0.5 s from before the detection. No
  `listen: detect`, no wake-word audio flag. During an answer, a new "Jarvis" sends `abort` with
  `reason: wake_word_detected`.
- Server: the connection is the wake (`fresh`). Cuts utterances with its own VAD (silence 0.7 s). Strips the wake word
  from Whisper's text (`WAKE_RE`, fuzzy `strip_wake` only when `after_wake`). Drops short clips as noise unless loud
  and sure. Barge-in needs "Jarvis..." in the text or the `abort`.

## Proposed contract
### 1. The speaker announces each wake, with timing
Right after `hello` (and on a wake during an answer, alongside `abort`), the speaker sends:
```json
{"type": "wake", "word": "jarvis", "detect_at_ms": 500, "word_ms": 620, "uptime_ms": 156160}
```
*(Edited 2026-12-08 by the Linux session; reasons in "Linux review" below.)*
- Positions are in ms of audio **in this connection's stream**, counted from its first binary frame (offset 0). One
  reference for both cases: a fresh wake (the stream starts with pre-wake audio) and a wake during an answer (the
  stream is already running live; no pre-wake is prepended then).
- `detect_at_ms`: where WakeNet fired. Exact to one AFE fetch (32 ms). For a fresh wake it equals the pre-wake length
  (500 ms today). This is the only exact point the firmware has; it is **not** the end of the word.
- `word_ms`: WakeNet's `wake_word_length` (samples, converted), sent as reported. Unverified: log it against
  transcripts before the server relies on it. If it proves right, the word spans
  `[detect_at_ms - delay - word_ms, detect_at_ms - delay]` for an unknown `delay`.
- No `score`: the AFE fetch result has none (see below). `uptime_ms` for matching serial logs to Mac turns.
- Ordering: `wake` is sent after the channel is open (after `hello`) and before the first binary frame of a fresh wake.
- If a frame is ever dropped, the speaker sends `{"type": "audio_gap", "at_ms": N, "ms": M}` so positions stay right.

### 2. The server cuts by position, not by text
*(Edited 2026-12-08, Linux session: the firmware cannot give the word's end, only the detection point.)*
- Do **not** cut at `detect_at_ms`: in a one-breath command "turn"/"stop" starts *before* it (that is why pre-wake
  exists; measured 2026-12-07: first word kept 6/6 with 500 ms pre-wake vs lost 3/8 without).
- Position-guided instead: give Whisper the audio from the stream start, ask for word timestamps, and drop the words
  that end before `detect_at_ms` and match the wake word (fuzzy). The position says *where* to look; the text match only
  has to work inside that window, not across the whole utterance.
- Everything after the dropped wake word is the command: the server's VAD starts there.
- Whisper still sees the command audio only; `strip_wake` stays as a fallback for clients that don't send `wake`
  (the headset, older firmware).

### 3. Barge-in and follow-ups use the message, not the text
- A wake during an answer is `abort` + `wake` (in that order; both after the detection, while audio keeps streaming
  live): the answer stops and the speech after the wake word at `detect_at_ms` is the new command. Speech without a
  `wake` never interrupts (as now).
- Follow-ups only when the last reply asked a question (as now).

### 4. Versioning
`hello` carries `"wake_contract": 1`. The server uses position-based cutting only when it sees it; otherwise it keeps
today's behaviour. Either side can be updated first without breaking the other.

## What the server deletes once this works (measured first)
- The "lone short word right after waking" rule (`ONE_WORD_S`) and the `after_wake` text stripping for the speaker.
- Treating Whisper's "Thank you."/"Perfect." clips at the start of a wake as noise (they will no longer be sent to
  Whisper).
- Probably the quiet-speech rescue, if the VAD starting at the right point fixes the undercount (check the
  `quiet_rescue` events first).

## Test (pre-registered before building; never loosened)
Same routine as the firmware tests, on the new build + server:
- 10x "Jarvis, turn on/off the kitchen lights" in one breath, idle: at least 9/10 switched.
- 10x the same with a half-second pause: at least 9/10, and no clip answered as a separate question.
- 10x "Jarvis, stop" over music: at least 8/10 stopped (music is the hard case; the echo setting is a separate test).
- No regression: "Jarvis" over an answer still interrupts; plain room speech still never does.
If it fails, roll back both sides (firmware backup image; server change behind `wake_contract`).

## Open questions
1. (Linux) What does WakeNet expose: the detection frame only, or also the word's start/end? Its typical delay after
   the word ends?
2. (Linux) Can the pre-wake buffer be sized to always include the whole word (e.g. 1.0 s), so the server always has
   the boundary inside the audio it gets?
3. (Mac) The server's VAD and Whisper on the command audio only: does that also fix "Perfect."-type clips? Expected
   yes; measure.
4. (Mike) Is losing the old firmware path (no `wake` message) acceptable once both sides are updated? The fallback
   stays either way.

## Linux review (2026-12-08)
Paths are under `firmware/xiaozhi-esp32/`; ESP-SR headers under `managed_components/espressif__esp-sr/include/esp32s3/`.

1. **What WakeNet/the AFE reports.** READ (`esp_afe_sr_iface.h:30-51`): per fetch, `wakeup_state` (DETECTED on the
   detection frame only), `wake_word_index`, `wakenet_model_index`, `trigger_channel_id`, and `wake_word_length`
   ("the length of wake word, in samples"). No score, no start or end time. `data_volume` reads 0.0 dB in this mode
   (measured). Delay from the end of "Jarvis" to the detection: not reported, not measured. INFERRED from 2026-12-07
   transcripts: with 0.5 s of pre-wake the first word came back 6/6 and no "vis" appeared, while you saw "Vis, stop."
   in other tries, so the delay is roughly 0.3-0.5 s and varies. `wake_word_length` is worth logging next to
   transcripts before trusting it.
2. **A 1.0 s pre-wake.** Yes. Memory: 1.0 s = 32 KB in PSRAM (0.5 s today is 16 KB; PSRAM has ~4.7 MB free; internal
   RAM is not touched, `CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=1024`). **The real cost is latency:** pre-roll drains at one
   60 ms frame per 32 ms fetch (`afe_audio_engine.cc`, HandleVoiceResult; the encode queue holds 2 frames and drops the
   oldest, `audio_service.h:41`, `audio_service.cc:589`), so a backlog B reaches live after about 1.14 x B. Today
   0.5 s adds ~0.57 s before the server hears the end of the command; 1.0 s would add ~1.1 s. Draining 2 frames per
   fetch would halve that but needs its own test (drops are logged, see 4).
3. **`word_end_offset_ms`.** It can only be the detection point. The firmware does not know where the word ended; a
   fixed "detection minus delay" would cut into "turn" when the delay is short. Hence `detect_at_ms` + position-guided
   stripping above, not a blind cut.
4. **Frame drops.** Two places, both drop the oldest instead of blocking: the encode queue (2 frames; counted and
   logged at most once a second: `audio_service.cc:589-606`) and the send queue (2.4 s; **not counted or logged**:
   `audio_service.cc:499-501`). No encode drops in any capture on 2026-12-07. Sending `audio_gap` is feasible: count
   at both points and report through the application. Position needs a samples-sent counter (below).
5. **Changes to the draft (made above):** removed `score` (not available); replaced `audio_before_ms` +
   `word_end_offset_ms` with `detect_at_ms` (+ unverified `word_ms`) in one stream-position reference, because a wake
   during an answer has no pre-wake and its audio is already streaming; stated the ordering; section 2 changed from a
   cut to position-guided stripping. `hello` field `wake_contract`: fits (`websocket_protocol.cc:210`,
   GetHelloMessage).

**Firmware work (one patch, roughly 120 lines; after agreement):**
- `main/audio/engines/afe_audio_engine.{h,cc}`: count samples emitted per connection; at detection record
  `detect_at_ms` (fresh wake: pre-wake length; open conversation: samples emitted + buffered) and `wake_word_length`.
- `main/audio/audio_service.{h,cc}`: pass that through; count drops at both queues and expose them.
- `main/application.cc`: send `wake` after the channel opens and before voice processing starts (StartListeningAudio),
  and right after `abort` for a wake during an answer; send `audio_gap` when drops are counted.
- `main/protocols/websocket_protocol.cc`: `"wake_contract": 1` in `hello`.
- Optional, separate tests: pre-wake 1.0 s (one constant), drain 2 frames per fetch.
