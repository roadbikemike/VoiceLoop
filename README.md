# VoiceLoop

A fully local voice assistant for Apple Silicon Macs: "hey jarvis" -> Whisper (MLX) -> Ollama (qwen3.6, thinking off) -> Kokoro,
with web search, weather, a calendar, long-term memory, timers, reminders and alarms, and Home Assistant. Everything runs on the Mac; only searches and weather
lookups go out.

## Setup

Needs an Apple Silicon Mac (tested: 32 GB, macOS, Python 3.13), [Ollama](https://ollama.com), a microphone and
speaker or a headset.

```sh
./setup.sh                      # venv, packages, wake word and voice files (~0.5 GB)
ollama pull qwen3.6:35b         # the language model (~23 GB); any Ollama model with tools works, set `model`
cp config.example.toml config.toml   # optional: every setting with its default; set home_city
```
The Whisper model (~1.6 GB) downloads on first run. Wake word: [livekit-wakeword](https://github.com/livekit/livekit-wakeword)
"hey jarvis"; voice: [Kokoro](https://github.com/thewh1teagle/kokoro-onnx); web search: Parallel's free MCP
(the question text is sent to it; `mcp_url = ""` turns it off); weather: [Open-Meteo](https://open-meteo.com).

### Home Assistant (optional)
Reads every device you expose to voice (lights, sensors, motion) and switches only the ones you list.
1. In Home Assistant: add the **Model Context Protocol Server** integration; create a **non-admin** user and a
   long-lived access token for it (Profile -> Security); expose devices on Settings -> Voice assistants -> Expose.
2. Save the token: `pbpaste > data/ha_token.txt && chmod 600 data/ha_token.txt` (data/ is git-ignored).
3. In `config.toml`:
   ```toml
   ha_url = "http://homeassistant.local:8123/api/mcp/assist"   # device control only, not /api/mcp
   ha_writable = ["Kitchen Lights"]                             # the only devices voice may switch
   ```
"Turn on the kitchen lights" is handled in code and answered only after Home Assistant confirms; questions
("is the porch light on?", "temperature outside?") get the live state of every exposed device first.

### Room speakers (optional)
For [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) speakers (tested protocol: v1, Opus, 60 ms frames). The speaker
hears "Jarvis" and cancels its own echo; the Mac does the rest. Details and setup: `voiceloop/frontends/device_ws.py`.
1. Firmware: set `CONFIG_OTA_URL` to `http://<this Mac>:8765/xiaozhi/ota/`. **Left at its default the speaker asks the
   vendor's cloud where to connect and saves that answer**, so your voice would go there.
2. Run the server once and boot the speaker: it is refused and its MAC is logged. Add it to `device_ids` in `config.toml`.
3. Firewall: let the speakers' network reach the Mac on port 8765 only, and block the speakers from the internet.
Timers set on a speaker ring on it while it is connected, otherwise on the Mac (it only connects after "Jarvis").

**Firmware** for the ESP32-S3-Korvo-2 (`firmware/`): xiaozhi-esp32 v2.6.0, English, "Jarvis" (`wn9_jarvis_tts`),
device-side echo cancellation, wake-word audio sent to the Mac. Needs ESP-IDF `release/v6.1` in `~/esp/esp-idf`
(about 5.5 GB with its tools). Put the Mac's address in `firmware/local.env` (git-ignored):
`OTA_URL=http://<Mac IP>:8765/xiaozhi/ota/`, then `firmware/build.sh` and, the first time, `ERASE=1 firmware/flash.sh`.
On first boot the speaker opens a Wi-Fi hotspot to set up your 2.4 GHz network from a phone.

## Run

| What | Command |
|---|---|
| Voice, headset | `.venv/bin/python wake.py` (same as `.venv/bin/python -m voiceloop.frontends.headset`) |
| Room speakers (Xiaozhi) | `.venv/bin/python -m voiceloop.frontends.device_ws` (add `--with-headset` to run the headset too, one assistant) |
| Speaker check | `.venv/bin/python tools/fake_device.py` (a fake speaker over the network: 10 questions, abort, idle close) |
| Typed chat | `.venv/bin/python -m voiceloop.frontends.chat` (`--speak` reads answers aloud; wake.py opens it, speaking, when no mic is connected) |
| Review notes, timers, log | `.venv/bin/python -m voiceloop.cli memory list` / `memory history` / `memory undo` / `memory forget <words>` / `timers` / `reminders` / `turns 20` |
| Speed check | `.venv/bin/python tools/measure_first_audio.py` (10 questions: time to first speech audio) |
| Wake-word check | `.venv/bin/python tools/diag_wakeword.py` (15 s: mic level and "hey jarvis" score each second) |
| Tests | `.venv/bin/python -m pytest tests` (offline, ~1 s) and `... -m pytest tests --live` (Ollama + internet, ~30 s) |

Settings: defaults in `voiceloop/config.py`, all listed in `config.example.toml`; override them in `config.toml`
or with environment variables (`VOICE_MODEL`, `SPEAK=0`, `TTS=say`, `HOME_CITY`, `FOLLOWUP_S`, `THINK_BUDGET`, ...).

## Architecture (2026-11-28)

```
front ends (turn-taking, audio)          core (no audio)                       skills (one file each)
  frontends/headset.py  -- text -->  core.Assistant.handle()  -- hooks -->  timers, reminders, memory, home, calendar, weather, web_search
  frontends/chat.py                     llm.py (Ollama)
  frontends/device_ws.py (speakers)                        |
                                        db.py (SQLite)  <----------------------+
                 <-- sentences, notices (timer rings) --
speech/stt.py, speech/tts.py: Whisper and Kokoro on plain audio arrays (any front end can use them)
```

`Assistant.handle(text, conversation, on_sentence, on_text, cancel)` runs, in order:
1. **Skill commands**: handled in code, so the model can't skip them (timers, "remember/forget").
2. **before_llm hooks**: fetch data the model tends to skip fetching (weather; web search for "latest/today" questions).
3. **The model**, with every skill's tools and prompt section, streamed sentence by sentence (`cancel` stops it).
4. **after_turn hooks**, in the background (memory learns facts). Each turn is logged in the `turns` table.

Skills never touch audio. To say something unprompted they send a `Notice`; each front end delivers it its own way
(headset speaks it after an alarm, chat prints it). Timers ring on the front end that set them.

**Room devices.** `frontends/device_ws.py` is the proof: it only calls `stt.transcribe_scored`, `Assistant.handle`
(with `on_sentence` feeding `tts.synthesize`, and `abort` setting `cancel`) and registers a notifier per speaker. The
core, skills and database didn't change. Front ends can run together in one process (`--with-headset`) and share
one assistant, so timers ring once, on the device that set them.

### Storage: `data/voiceloop.db` (SQLite)
- `facts` + `fact_events`: notes about the user; every add/replace/forget is an event, deletes are soft,
  `cli memory undo` reverts the last change.
- `timers`, `reminders` (reminders and alarms): survive restarts; one due while it was off is announced at start.
- `conversations`, `turns`: what was heard and answered, which skill handled it, tools used, timings.
- Schema changes: append to `MIGRATIONS` in `db.py` (never edit an old one).
- Older versions kept memory.json, timers.json and turns.csv; they are imported once and renamed `*.imported`.
  Old files, the pre-restructure code and recordings live in `archive/` (git-ignored) until deleted on purpose.

### How to add a skill
Create `voiceloop/skills/<name>.py`, define a class with any of the hooks in `voiceloop/base.py`, end with
`SKILL = <class>`, and add `tests/test_<name>.py`. It loads automatically. Example:

```python
from ..base import Skill

class Coin(Skill):
    name = "coin"
    def commands(self, turn):
        if "flip a coin" in turn.text.lower():
            import random
            return random.choice(["Heads.", "Tails."])

SKILL = Coin
```
Prefer `commands` (code) for anything with a clear phrasing, and `before_llm` for data the model must have;
leave free-form questions to the model. A skill that needs stored data gets a table via a new migration.

## Rules we keep
- Tests are added for new behaviour and never loosened to make a change pass.
- Keep `num_ctx` constant (Ollama reloads the model when it changes: 11-14 s).
- The model never decides what is saved (memory) or whether a timer is set.

## History and measurements
- 2026-11-23: ask.py (Enter to record) then wake.py end to end. MEASURED over 9 turns: speech-to-text 0.30-0.41 s,
  model first word 0.17-0.25 s, last word -> voice 1.32-2.76 s (median 1.95 s; target < 2 s). Kokoro waiting for a
  whole first sentence is the biggest delay. Wake scores 0.51-0.82 (threshold 0.5).
- 2026-11-23: internet via Parallel's free keyless web search MCP and Open-Meteo. qwen3.6 (thinking off) skips tools
  on some current questions, so search runs first for them. Search 0.6-0.7 s. qwen3.8:27b chose tools correctly but
  took 9-37 s per decision: too slow for voice.
- 2026-11-23..28: interrupt ("stop" / "hey jarvis"), persistent Bluetooth output stream (PortAudio -50/-9986 fixes),
  Whisper "Thank you." noise filter, memory (background extractor), timers.
- 2026-11-28: restructure into core + skills + SQLite + typed chat (this layout). Found and fixed on the way:
  the model made up weather instead of calling the tool (3/3 with the old code), so weather is now fetched first;
  memory learned "has children" from a question, so questions are never learned from.
- 2026-11-28: follow-ups lost their first word (a blind 0.6 s mic drain after each answer); now only audio from
  before our voice ended (+0.25 s Bluetooth lag) is skipped. Calendar skill: the model put Thanksgiving 2026 on
  Nov 27; every prompt now carries exact dates and holidays (`holidays` package, `holiday_country` setting).
- 2026-11-28: reminders and alarms ("remind me at 3 to ...", "wake me up at 6:30", snooze), times parsed in code.
  Faster first word: the first clause (4+ words, up to a comma) is spoken before the rest of the sentence.
  MEASURED (tools/measure_first_audio.py, 10 questions, no search): question -> first speech audio ready,
  median 1.84 s with whole sentences vs 1.26 s with the first clause; a second run (after the prompt change)
  1.61 s vs 1.22 s. So about 0.4-0.6 s sooner; answers vary run to run.
  The clock moved to the end of the system prompt so Ollama can reuse the unchanged start between minutes.
- 2026-11-28: thinking budget (`think_budget_s`): reasoning questions think for a few seconds, then answer from
  the notes. Pre-registered test (tools/think_test.py, 20 questions): 19/20 right without, 20/20 with, +2.7 s
  median wait. The rule was +3 right, so it ships off; saying "think about ..." still turns full thinking on.
- 2026-11-28: search results sorted newest first and labelled with their age (a final score was being cut off
  behind older schedule pages); dated search queries; follow-ups much quieter than the speaker, low-confidence
  or not in English are ignored (someone talking in another room).
- 2026-11-28: Home Assistant through its MCP server. With HA's tools handed to the model (thinking off): 9/20
  right; it said "the lights are now off" when they weren't and answered "temperature outside" from the internet.
  So the home skill switches in code (only `ha_writable` devices, reply only after HA confirms) and hands the model
  the live state for questions. Pre-registered 20 phrases: 19/20, then 20/20 on three runs after catching
  "lighting on"; nothing but the allowed light was ever switched. Switch ~0.05 s; state read ~0.02 s.
- 2026-11-29: code review fixes. "Remember to / don't / should I turn off the lights" no longer switch anything;
  "temperature in <city>" goes to weather; home questions never go to web search; when Home Assistant is down,
  questions wait once then skip it for 60 s, and weather still answers; a quick on-then-off no longer gives a false
  "didn't turn on"; MCP calls are shared safely between threads and only a dropped session is retried.
  Live 20 phrases: 20/20 on three runs, 18/20 on one (misses not captured); nothing but the allowed light switched.
- 2026-11-29: no microphone (Mac mini, headset off) -> wake.py opens typed chat with spoken answers instead of
  crashing. Phone numbers and long codes are spoken digit by digit in groups ("+1555..." was read as billions);
  prices, years, round numbers and numbers with commas are left alone (`speech/tts.py: spoken`).
- 2026-11-29: room-speaker server (Xiaozhi protocol v1, checked against the firmware source). Pre-registered fake-
  speaker test (tools/fake_device.py, real Whisper/Ollama/Kokoro/Opus over the network): hello 0.71 s, abort -> tts stop
  at once with no voice after it, protocol order and idle close PASS. FAIL: 9/10 right (macOS `say`'s "hot" was heard as
  "hard"), and last word -> first voice median 2.23 s (2.07-2.59 s) against a 2.0 s rule. Not yet run on the real speaker.
- Tested with a Bluetooth headset (16 kHz mono mic over HFP). Remote-desktop tools may forward the Mac's audio
  to the remote machine; mute audio in the remote session.
