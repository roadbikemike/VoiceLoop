"""Settings. Defaults below, overridden by config.toml in the project folder (optional), overridden by the
environment variables listed in ENV (the same names the old wake.py used)."""
import dataclasses
import os
import tomllib
from dataclasses import dataclass, field

from . import HERE


@dataclass
class Settings:
    # language model
    model: str = "qwen3.6:35b"
    ollama_url: str = "http://localhost:11434"
    num_ctx: int = 8192               # never change between requests: Ollama reloads the model (11-14 s)
    history_chars: int = 16000        # ~4.5k tokens of conversation, leaving room for the answer
    max_turns: int = 10               # back-and-forths kept in one conversation
    holiday_country: str = "US"       # calendar skill: country code for holidays
    home_city: str = ""               # e.g. "Portland, Oregon" for "what's the weather?"
    telegram_env: str = os.path.join(HERE, "data", "telegram.env")  # watches: TELEGRAM_BOT_TOKEN, TELEGRAM_HOME_CHANNEL
    telegram_inbound: bool = True     # answer messages sent to the bot from the owner's chat
    music_output: str = ""        # radio: part of an output device's name ("" = the Mac's built-in speakers)
    # skills
    use_tools: bool = True            # internet lookups
    mcp_url: str = "https://search.parallel.ai/mcp"  # free keyless web search MCP; "" = off
    mcp_key_file: str = os.path.join(HERE, "data", "parallel_key.txt")  # optional API key: higher limits than keyless
    mcp_result_chars: int = 3500      # search text handed to the model (newest first); more = slower
    use_memory: bool = True
    memory_max: int = 200
    memory_prompt_chars: int = 4000
    disabled_skills: list = field(default_factory=list)
    ha_url: str = ""                  # Home Assistant MCP, e.g. "http://homeassistant.local:8123/api/mcp/assist"; "" = off
    ha_token_file: str = os.path.join(HERE, "data", "ha_token.txt")  # long-lived access token (use a non-admin HA user)
    ha_writable: list = field(default_factory=list)  # the only devices voice may switch, e.g. ["Kitchen Lights"]
    # room devices (frontends/device_ws.py: Xiaozhi speakers)
    device_port: int = 8765           # the speakers connect here (config request and WebSocket)
    device_host: str = "0.0.0.0"      # listen on every network; firewall it to the speakers' network
    device_ids: list = field(default_factory=list)  # MAC addresses allowed to connect, e.g. ["aa:bb:cc:dd:ee:ff"]
    save_clips: int = 0  # keep the last N utterance recordings in data/clips (local only, for diagnosing bad pickup); 0 = off
    radio_cache_file: str = os.path.join(HERE, "data", "radio_cache.json")  # the last station search per request, used when the radio directory is down; "" = off
    speaker_metrics_file: str = os.path.join(HERE, "data", "speaker_metrics.jsonl")  # per utterance: level, noise, confidence, outcome (no audio); "" = off
    keep_warm_min: float = 5          # room-speaker server: refresh Whisper, the voice and the model every N minutes so the
                                      # Mac doesn't swap them out while idle (8 s + 20 s first answer, 2026-12-07); 0 = off
    device_reports_file: str = os.path.join(HERE, "data", "device_reports.json")  # each speaker's last start-up report (firmware, Wi-Fi), for "speaker status"; "" = off
    voice_level: float = 1.0          # room speakers: answers this loud (0.6 = a bit over half); music has its own level
    music_levels_file: str = os.path.join(HERE, "data", "music_levels.json")  # each speaker's music level, kept across restarts; "" = off
    device_secret_file: str = os.path.join(HERE, "data", "device_secret.txt")  # made on first run; device tokens
    # speech
    stt_engine: str = "whisper"       # whisper (default) or qwen3 (Qwen3-ASR; tested 2026-12-08, see Qwen3STT)
    qwen_asr: str = "Qwen/Qwen3-ASR-1.7B"  # ...its model (0.6B: "Qwen/Qwen3-ASR-0.6B", about 1 GB less memory)
    qwen_aligner: str = "Qwen/Qwen3-ForcedAligner-0.6B"  # ...and the model that times each word
    qwen_context: str = ""            # ...a hint for what it will hear, e.g. "Jarvis" (it wrote "Nervous"/"Harvest"/"Service" for the wake word; 4 of 50 clips fixed, 2026-12-08); "" = off
    whisper: str = "mlx-community/whisper-large-v3-turbo"
    # Vocabulary hint for Whisper (initial_prompt); "" = off. Off since 2026-12-06: synthetic voices said it helps
    # (tools/stt_bias_test.py: commands 92.7% -> 98.6%), but on the real speaker soft "turn on the kitchen lights" came
    # out as "play." (confidence -0.29) on its first evening. Retry only measured on real recordings.
    whisper_hint: str = ""
    tts: str = "kokoro"               # kokoro or say
    kokoro_voice: str = "af_heart"    # others: af_bella, af_nicole, am_adam, bf_emma, bm_george...
    kokoro_speed: float = 1.0         # 1.0 normal; 1.1-1.2 brisker
    say_voice: str = ""               # macOS voice for tts=say, e.g. "Samantha"
    speak: bool = True
    first_clause_words: int = 4       # speak the first clause early if it has this many words (0 = off)
    think_budget_s: float = 0.0       # think this long on reasoning questions before answering (0 = off)
    # headset front end
    wake_threshold: float = 0.5
    silence_ms: int = 700             # quiet time that ends your question
    no_speech_s: float = 5.0          # give up if you say nothing after the chime
    max_s: float = 20.0               # longest question
    followup_s: float = 8.0           # follow-up window without the wake word (0 = always say hey jarvis)
    wake_contract: bool = True        # use the speaker's wake message to cut the wake word by position (false = text only)
    wake_reach_back: bool = True  # wake contract: the command clip starts at the wake detection point at the latest (env WAKE_REACH_BACK)
    keep_decoder: bool = True  # one Opus decoder per speaker across connections (stops the burst at the start of a fresh wake; env KEEP_DECODER)
    close_after_answer: bool = True   # an answer ends the conversation unless it asked you something (a TV in the room kept it open)
    barge_in_needs_wake: bool = True  # while it is answering, only "Jarvis ..." interrupts, not any speech (a TV cut answers off)
    followup_level: float = 0.5       # a follow-up must be at least this loud vs the voice that woke it (0.35 before 2026-12-06)
    followup_min_confidence: float = -1.0  # ...and Whisper at least this sure (avg log-prob; 0 = certain)
    min_confidence: float = -1.0      # the words after "Jarvis" below this (Whisper guessing): "Sorry, I didn't catch that"
    min_voiced_s: float = 0.3         # less speech than this in a clip = noise
    # ...unless it is loud and Whisper is sure: a short word ("Stop.") measured 0.10-0.29 s (room speaker, 2026-12-07)
    short_min_s: float = 0.08         # never less than this (a 0.03 s door bang came out as "All right.")
    short_loud_level: float = 0.009   # as loud as real speech on the speaker (noise clips: mostly 0.001-0.006)
    quiet_rescue: bool = True         # addressed speech Whisper is sure of is kept even if little of it counted as speech
    quiet_rescue_confidence: float = -0.6  # ...at least this sure (your clean commands: -0.3 to -0.57)
    quiet_rescue_words: int = 3       # ...and at least this many words
    wake_rescue: bool = True          # right after "Jarvis" (wake contract): a command Whisper reads is kept even when the voice detector counted little or no speech
    wake_rescue_confidence: float = -0.8  # ...at least this sure (measured 2026-12-08: your quiet corner commands read -0.4 to -0.75)
    wake_rescue_min_s: float = 0.3    # ...with at least this long above the room after the wake detection
    wake_rescue_after_s: float = 3.0  # no clip by this long after the wake: read the audio since the detection anyway
    vad_gain_after_wake: float = 6.0  # the voice detector hears the audio this much louder after "Jarvis" (Whisper still reads the original); 1 = off. Measured 2026-12-08: your quiet commands 0.1 s -> 0.4-0.8 s detected, room noise still silent
    vad_gain_window_s: float = 6.0    # ...for this long after the wake detection
    short_min_confidence: float = -1.0
    # storage
    db_path: str = os.path.join(HERE, "data", "voiceloop.db")


ENV = {"VOICE_MODEL": "model", "STT_ENGINE": "stt_engine", "WAKE_THRESHOLD": "wake_threshold", "SILENCE_MS": "silence_ms",
       "SAY_VOICE": "say_voice", "SPEAK": "speak", "TTS": "tts", "KOKORO_VOICE": "kokoro_voice", "KOKORO_SPEED": "kokoro_speed",
       "FOLLOWUP_S": "followup_s", "WAKE_CONTRACT": "wake_contract", "WAKE_REACH_BACK": "wake_reach_back", "KEEP_DECODER": "keep_decoder", "WAKE_RESCUE": "wake_rescue", "TOOLS": "use_tools", "HOME_CITY": "home_city", "MUSIC_OUTPUT": "music_output","MCP_URL": "mcp_url",
       "MEMORY": "use_memory", "VOICELOOP_DB": "db_path",
       "THINK_BUDGET": "think_budget_s", "HA_URL": "ha_url"}


def _cast(kind, value):
    if kind is bool:
        return str(value).strip().lower() not in ("0", "false", "no", "off", "")
    return kind(value)


def load(path=os.path.join(HERE, "config.toml"), environ=os.environ):
    s = Settings()
    kinds = {f.name: type(getattr(s, f.name)) for f in dataclasses.fields(s)}
    if os.path.exists(path):
        with open(path, "rb") as f:
            for k, v in tomllib.load(f).items():
                if k not in kinds:
                    raise ValueError(f"config.toml: unknown setting {k!r}")
                setattr(s, k, v if kinds[k] is list else _cast(kinds[k], v))
    for env, name in ENV.items():
        if env in environ:
            setattr(s, name, _cast(kinds[name], environ[env]))
    if s.db_path != ":memory:" and not os.path.isabs(s.db_path):
        s.db_path = os.path.join(HERE, s.db_path)  # relative paths are relative to the project folder
    for name in ("ha_token_file", "device_secret_file", "mcp_key_file", "telegram_env", "speaker_metrics_file",
                 "device_reports_file", "music_levels_file", "radio_cache_file"):
        if getattr(s, name) and not os.path.isabs(getattr(s, name)):
            setattr(s, name, os.path.join(HERE, getattr(s, name)))
    return s
