# Wake contract between the speaker and the server (DRAFT for review)

Drafted 2026-12-07 by the Mac session for Mike and the Linux session to review. **Nothing is built from this yet.**
Agree it first (both sessions + Mike), then build both sides together, test once, then delete the server heuristics
listed at the end.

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
{"type": "wake", "word": "jarvis", "score": 0.91,
 "audio_before_ms": 500, "word_end_offset_ms": 480, "uptime_ms": 156160}
```
- `audio_before_ms`: how much of the audio that follows (from the first frame of this wake) was recorded before the
  detection.
- `word_end_offset_ms`: where, measured from the first audio frame of this wake, the wake word ended (the detection
  point minus WakeNet's known delay, if the firmware can tell; otherwise the detection point). **Open question for the
  Linux session: what can WakeNet/AFE report here, and how exact is it?**
- `score`, `uptime_ms`: for the server's metrics and for matching serial logs to Mac turns.
- Frame numbering: the first binary frame after `wake` is offset 0. If a frame is ever dropped, the speaker says so
  (`{"type": "audio_gap", "ms": N}`) so offsets stay right.

### 2. The server cuts by position, not by text
- Audio before `word_end_offset_ms` is the wake word: it is never transcribed as part of the command.
- Everything after it is the command: the server's VAD starts there, so "turn" said in one breath is kept.
- Whisper still sees the command audio only; `strip_wake` stays as a fallback for clients that don't send `wake`
  (the headset, older firmware).

### 3. Barge-in and follow-ups use the message, not the text
- A wake during an answer is `abort` + `wake`: the answer stops and the next clip after `word_end_offset_ms` is the new
  command. Speech without a `wake` never interrupts (as now).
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
