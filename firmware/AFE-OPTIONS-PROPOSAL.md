# Proposal for the Linux machine: look at the speaker's audio front end (read-only)

Written 2026-12-07 for Claude on the Linux box (it has ESP-IDF and the full build tree). **Look and report. Do not
build, flash, or change any file except this one (append your findings under "Findings").**

## Why
The two-mic build (`patches/voiceloop-two-mics.patch`) works well in a quiet room. Remaining weaknesses in general use,
measured on the Mac (`data/speaker_metrics.jsonl`, `turns.level/noise/confidence`):
- Quiet or far speech (level about 0.002 to 0.004) is misheard or clipped; Whisper fails near 0.003.
- The start of a sentence is sometimes clipped, especially right after the speaker has played something.
- A TV in the room puts speech into the mics (the founder will not move the speaker for now). We do not expect the
  stock front end to fix that; we want to know if any option helps, and which settings are worth a test build.

Pass/fail for any later build is already written in `FAR-FIELD-PLAN.md` (9/10 or better at 10 ft, no loss at 4 ft, wake
word over music still works). One change per build, measured the same way. Nothing here loosens that.

## Current configuration (read from `main/audio/engines/afe_audio_engine.cc`, lines about 126-195)
`AFE_TYPE_FD`, `AFE_MODE_LOW_COST`, input `MMR` (mic, mic, echo reference), `aec_mode = AEC_MODE_FD_LOW_COST`,
`aec_nlp_level = AEC_NLP_LEVEL_VERYAGGR`, `ns_init = false`, `agc_init = false`, VAD on, `memory_alloc_mode =
AFE_MEMORY_ALLOC_MORE_PSRAM`, boot log shows `se_init` on (BSS). ES7210 mic gain 36 dB of 37.5 (`voiceloop-mic-gain.patch`).
Board report: `minimum_free_heap_size` 4.7 MB; Wi-Fi plus a music stream are running at the same time as the front end.

## Questions (answer each with a file and line, or the doc page, from the ESP-SR version actually in the tree)
1. **`AFE_MODE_HIGH_PERF` vs `LOW_COST`** for two mics plus a reference on the ESP32-S3: what changes for AEC, speech
   enhancement (BSS or MASE), noise suppression and VAD? CPU load per core and PSRAM/heap cost? Does it leave room for
   Wi-Fi, the music stream and the wake-word model? Is there any published figure for this chip?
2. **Noise suppression** (`ns_init`): which models or algorithms exist in this ESP-SR version, their config fields, and
   their cost. Any known effect on speech recognition accuracy (artifacts)?
3. **AGC** (`agc_init`): modes and fields (target level, compression gain, limiter). Does it run after speech
   enhancement, so the server gets the leveled signal? Any pumping or noise-lifting risk noted?
4. **Echo cancellation**: every `aec_mode` and `aec_nlp_level` value available, filter length, and which is gentlest.
   Does `VERYAGGR` suppress speech that starts shortly after playback (double-talk)?
5. **Speech enhancement** (`se_init`): is it BSS, MASE, or both for 2 mics? Does it take or estimate a direction? Any
   DOA output or a way to fix a look direction or a null (relevant: the TV is at a fixed angle)? If not, say so plainly.
6. **Third mic:** `SCH_ESP32-S3-Korvo-2_V3.1.2_20240116.pdf` sheet 4. ES7210 MIC4: is it routed anywhere usable (a pad,
   a header), or unconnected?
7. **Raw channels to the server:** could the firmware send both mic channels (or the AFE input) to the Mac instead of
   the single processed channel? What bandwidth (Opus stereo) and what changes in `websocket_protocol.cc`? (This would
   allow server-side processing; it is only an option to price, not a recommendation.)
8. **Headroom now:** from `sdkconfig` and the boot log, how much CPU and PSRAM does the current front end use?

## Deliverable (append below)
- One short table: option, what it changes, cost, risk, **expected effect on general use** and **on the TV** (honest:
  "none" is a valid answer), and the exact config lines to change.
- A ranked list of at most three test builds, each one setting, with the exact patch you would write (as text; do not
  apply it) and how to roll back.
- Anything you could not determine, and what would answer it.
- Label each claim **READ** (from source or docs in the tree, with path) or **INFERRED**.

## Findings
Reported 2026-12-07 by the Linux box (read-only; ESP-SR v2.4.7 in the tree, algorithm libraries are binary).

- **HIGH_PERF vs LOW_COST:** two modes exist (`esp_afe_config.h:28-31`); AEC has FD_LOW_COST / FD_HIGH_PERF
  (`esp_aec.h:24-31`). CPU/PSRAM cost not in the tree. Not determined. Internal free RAM low point is already 8,004 bytes
  after a conversation plus stream (boot log), so skip until the cost is known.
- **NS:** WEBRTC or NET models exist, but with two-channel input "the SE(BSS) algorithm will be prioritized over the NS
  algorithm" (`esp_afe_config.h:180-181`). Skip.
- **AGC:** `agc_init`, `agc_mode` (WEBRTC/WAKENET), `agc_compression_gain_db`, `agc_target_level_dbfs`. Position relative
  to SE not determined. INFERRED: can pump and lift noise.
- **AEC:** NLP levels NORMAL=0, AGGR=1 (default), VERYAGGR=2 (`esp_aec_nlp.h:10-12`). We use VERYAGGR. INFERRED: it can clip
  speech right after playback.
- **SE:** single bool `se_init` (BSS). No fixed look direction or null; DOA is a separate module, not wired to the AFE.
- **MIC4:** only 1 uF caps on ADC_MIC4P/N in the V3.1.3 schematic text; INFERRED unusable.
- **Raw channels:** fetch result carries `raw_data` / `raw_data_channels`; 2-channel PCM about 64 KB/s. Needs an encoder
  bypass and a server-side frame flag. Not traced.
- **None of the options helps the TV.**

Ranked test builds (only after the enclosure is closed and measured; one setting per build; pass line unchanged):
1. `aec_nlp_level = AEC_NLP_LEVEL_AGGR` (clipped starts after playback).
2. `afe_config->afe_linear_gain = 2.0f;` (quiet speech; INFERRED weak, Whisper normalises level and noise doubles too;
   test offline first by scaling saved clips x2 through the server's speech detector and Whisper).
3. `agc_init = true; agc_mode = AFE_AGC_MODE_WEBRTC;`
Before each: `cp build/xiaozhi.bin ~/xiaozhi-<name>.bin`; roll back with `write-flash 0x20000`.

Decision 2026-12-07 (founder): these are small tweaks; build the enclosure and use the speaker first, then try one only
if a real problem remains.
