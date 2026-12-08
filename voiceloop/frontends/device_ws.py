"""Room devices: Xiaozhi speakers (ESP32-S3 running xiaozhi-esp32) talking to this Mac over WebSocket.

The speaker hears "Jarvis" itself (and cancels its own echo), connects, and streams its microphone as Opus. This
server finds where each question ends, answers with the same assistant as the headset (memory, timers, Home
Assistant), and streams the voice back as Opus. Protocol checked against xiaozhi-esp32 main on 2026-11-29:
docs/ota.md, docs/websocket.md, main/ota.cc, main/protocols/websocket_protocol.cc, main/application.cc.

Run:  .venv/bin/python -m voiceloop.frontends.device_ws                   speakers only
      .venv/bin/python -m voiceloop.frontends.device_ws --with-headset    speakers and the headset, one assistant
Setup:
  1. Firmware: set CONFIG_OTA_URL to http://<this Mac>:8765/xiaozhi/ota/ . Left at its default, the speaker asks
     the vendor's cloud where to connect and saves the answer, so your voice would go there.
  2. config.toml: device_ids = ["aa:bb:cc:dd:ee:ff"] (the speaker's MAC). Unknown speakers are refused and logged
     with their MAC, so the first boot tells you what to add.
  3. Firewall: let the speakers' network reach this Mac on device_port only; block the speakers from the internet.

One conversation: "Jarvis" (on the speaker) -> question -> answer -> follow-ups without the wake word -> the
connection closes after followup_s of quiet, and the speaker waits for "Jarvis" again. Talking over an answer
stops it ("stop" just stops; anything else is answered instead). Timers set on a speaker ring on it while it is
connected; otherwise they are spoken on the Mac (the speaker only connects after "Jarvis").
"""
import asyncio
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import types
import uuid
from dataclasses import dataclass

import numpy as np
from aiohttp import WSMsgType, web

from .. import config
from ..chime import chime, speaks, wav_path
from ..core import Assistant
from ..speech.opus import Decoder, Encoder
from ..skills.radio import parse
from .device_music import PATH as RADIO_PATH, DeviceMusic
from .device_status import DeviceStatus, Reports, boot_line
from .listening import END_RE, STOP_RE, THINK_RE, VAD, WAKE_RE, not_for_me, quiet_but_clear, strip_wake, strip_wake_by_position

OTA_PATH, WS_PATH = "/xiaozhi/ota/", "/xiaozhi/v1/"
SOURCE_PREFIX = "device:"
UP_RATE, DOWN_RATE, FRAME_MS = 16000, 24000, 60
LEAD_S = 0.4       # send the voice this far ahead of playback: covers Wi-Fi hiccups, short enough that "stop" is quick
BARGE_IN_S = 0.4   # talking over an answer must last this long (seconds of speech) to be checked at all
HELLO_S = 10.0     # the speaker gives up if our hello takes longer
REACH_CHUNKS = int(1.5 * 16000) // 512  # how far back a wake detection may pull the start of the command clip
WAKE_TOL_S = 0.2  # wake contract: speech that ends this long after the detection point is still the wake word
REREAD_CONF = -2.0  # a read this unsure is read once more before the server asks you to repeat
ONE_WORD_S = 0.7   # a single word this short right after the wake word is the wake word itself
MAX_FOLLOWUPS = 2  # answers to speech without "Jarvis" in a row; then the conversation ends (room chatter)


def token_for(secret, device_id):
    """Each speaker's token, derived from one secret: nothing per device to store, and a leaked token is one MAC's."""
    return hmac.new(secret.encode(), device_id.lower().encode(), hashlib.sha256).hexdigest()[:32]


def load_secret(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except FileNotFoundError:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        secret = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secret)
        return secret


def resample(audio, sr, rate):
    if sr == rate:
        return np.asarray(audio, np.float32)
    n = int(len(audio) * rate / sr)
    return np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)


def echo_of(text, said):
    """True if what we heard is mostly words we were just saying: our own voice leaking past the echo canceller."""
    heard = set(re.findall(r"[a-z']+", text.lower()))
    if not heard:
        return True
    ours = set(re.findall(r"[a-z']+", " ".join(said).lower()))
    return len(heard & ours) / len(heard) >= 0.5


@dataclass
class Utterance:
    audio: np.ndarray
    voiced_s: float
    level: float
    last_voice_at: float  # wall clock when the last speech arrived (for latency)
    start_n: int = 0      # stream position (samples) of audio[0]; the stream starts at the first frame of the connection
    voice_end_n: int = 0  # stream position where the last speech ended (the clip's trailing silence is after this)


class Segmenter:
    """Finds where each utterance starts and ends in a continuous 16 kHz stream. Silence is counted in samples,
    not wall time, so audio arriving in a burst (the 2 s of wake-word audio) is cut the same as live audio."""

    def __init__(self, vad, silence_s=0.7, max_s=20.0, preroll_s=0.3):
        self.vad, self.silence_n, self.max_n = vad, int(silence_s * UP_RATE), int(max_s * UP_RATE)
        self.pre_chunks = max(1, int(preroll_s * UP_RATE) // VAD.N)
        self.pending = np.zeros(0, np.float32)
        self.pre, self.seg = [], None
        self.voiced = self.quiet = 0
        self.energy, self.last_voice_at = 0.0, 0.0
        self.consumed = 0                  # samples run through the detector so far = the stream position
        self.start_n = self.voice_end_n = 0
        self.hist = []                     # (stream position, chunk) of the last ~1.5 s, for reach_back
        self.reach_n = None                # wake contract: the next utterance starts no later than this position
        self.gain, self.gain_from, self.gain_to = 1.0, 0, 0  # the detector hears this much louder between these positions

    def reach_back(self, n):
        """The speaker said the wake word was detected at stream position n: the command follows it, so the next
        utterance must include everything from n on, even if the detector fires late on a soft first word
        (2026-12-08: "Turn" lost, "on the kitchen lights" heard)."""
        self.reach_n = n

    def boost(self, gain, from_n, to_n):
        """Quiet commands right after the wake word: the detector (not Whisper) hears the stream `gain` times louder
        between these stream positions (2026-12-08: 0.1 s of a command detected -> 0.4-0.8 s, room noise still silent)."""
        self.gain, self.gain_from, self.gain_to = gain, from_n, to_n

    @property
    def in_speech(self):
        return self.seg is not None

    def feed(self, pcm, now):
        done = []
        self.pending = np.concatenate([self.pending, pcm])
        while len(self.pending) >= VAD.N:
            chunk, self.pending = self.pending[:VAD.N], self.pending[VAD.N:]
            at, self.consumed = self.consumed, self.consumed + VAD.N  # `at`: stream position of this chunk
            heard = chunk
            if self.gain != 1.0 and at + VAD.N > self.gain_from and at < self.gain_to:
                heard = np.clip(chunk * self.gain, -1.0, 1.0)
            voiced = self.vad(heard) > 0.5
            self.hist = (self.hist + [(at, chunk)])[-REACH_CHUNKS:]
            if self.seg is None:
                if not voiced:
                    self.pre = (self.pre + [chunk])[-self.pre_chunks:]
                    continue
                self.start_n = at - len(self.pre) * VAD.N
                lead = self.pre
                if self.reach_n is not None and self.reach_n >= self.start_n:
                    pass  # this clip began before the detection: it is the wake word itself; the command is next
                elif self.reach_n is not None:
                    back = [(p, c) for p, c in self.hist if p + VAD.N > self.reach_n and p < at]
                    if back and back[0][0] < self.start_n:
                        self.start_n, lead = back[0][0], [c for _, c in back]
                    self.reach_n = None
                self.seg, self.pre, self.voiced, self.quiet, self.energy = lead + [chunk], [], 0, 0, 0.0
            else:
                self.seg.append(chunk)
            if voiced:
                self.voiced, self.quiet, self.last_voice_at = self.voiced + 1, 0, now
                self.voice_end_n = at + VAD.N
                self.energy += float(np.mean(chunk ** 2))
            else:
                self.quiet += VAD.N
            if self.quiet >= self.silence_n or len(self.seg) * VAD.N >= self.max_n:
                done.append(self._cut())
        return done

    def flush(self):
        return self._cut() if self.seg is not None else None

    def _cut(self):
        u = Utterance(np.concatenate(self.seg), self.voiced * VAD.N / UP_RATE,
                      (self.energy / self.voiced) ** 0.5 if self.voiced else 0.0, self.last_voice_at,
                      self.start_n, self.voice_end_n)
        self.seg = None
        return u


class DeviceServer:
    def __init__(self, settings, assistant, stt, tts, make_vad=VAD, log=None):
        self.s, self.assistant, self.stt, self.tts, self.make_vad = settings, assistant, stt, tts, make_vad
        self.log = log or (lambda m: print(m, flush=True))
        self.secret = load_secret(settings.device_secret_file)
        self.allowed = {d.lower() for d in settings.device_ids}
        self.sessions = {}  # device id -> DeviceSession while connected
        self.loop = None
        self.music = {}     # device id -> DeviceMusic: kept across connections (the music plays while none is open)
        self.decoders = {}  # device id -> Opus decoder kept across connections: see DeviceSession.__init__
        for d in self.allowed:
            assistant.add_notifier(SOURCE_PREFIX + d, functools.partial(self.deliver, d))
            self.music[d] = DeviceMusic(d, log=self.log, levels_file=settings.music_levels_file)
            assistant.add_player(SOURCE_PREFIX + d, self.music[d])
        self.source_prefix = SOURCE_PREFIX
        self.reports = Reports(settings.device_reports_file)  # each speaker's last start-up report (diagnostics)
        status = DeviceStatus(assistant.ctx, self)
        assistant.skills.append(status)
        assistant.ctx.skills[status.name] = status

    def app(self):
        app = web.Application()
        app.router.add_route("*", OTA_PATH, self.ota)  # POST, or GET when the speaker has no body to send
        app.router.add_get(WS_PATH, self.websocket)
        app.router.add_get(RADIO_PATH + "{token}.ogg", self.radio)

        async def closing(_app):  # Ctrl+C / kill: don't wait on speakers that stay connected
            for session in list(self.sessions.values()):
                await session.close()
        app.on_shutdown.append(closing)

        async def started(_app):
            self.loop = asyncio.get_running_loop()
        app.on_startup.append(started)
        return app

    def known(self, request):
        did = request.headers.get("Device-Id", "").lower()
        if did in self.allowed:
            return did
        self.log(f"[device: refused {did or 'a request with no Device-Id'} from {request.remote}; "
                 "if it's yours, add its MAC to device_ids in config.toml]")
        return None

    async def radio(self, request):
        """The stream the speaker was told to fetch (its notify message). Only a token we just issued works."""
        token = request.match_info["token"]
        for did, music in self.music.items():
            if music.token and music.token == token:
                self.log(f"[radio: speaker {did} fetched the stream ({request.headers.get('User-Agent', '?')})]")
                return await music.serve(request, token, web)
        self.log(f"[radio: refused a stream request from {request.remote} (no such token)]")
        return web.Response(status=404)

    async def ota(self, request):
        """The speaker's start-up config request. Only `websocket` and `server_time`: no `activation` (no pairing
        with the vendor's site), no `mqtt` (that would select MQTT), no `firmware` (never auto-update)."""
        did = self.known(request)
        if not did:
            return web.json_response({"error": "unknown device"}, status=403)
        now = time.time()
        east = -(time.altzone if time.localtime(now).tm_isdst > 0 else time.timezone)
        report = None
        if request.can_read_body:
            try:
                report = await request.json()
            except Exception:
                report = None
        if isinstance(report, dict):
            self.reports.put(did, report)
            self.log(f"[device {did}: started; {boot_line(report)}]")
        else:
            self.log(f"[device {did}: sent its config]")
        return web.json_response({
            "websocket": {"url": f"ws://{request.host}{WS_PATH}", "token": token_for(self.secret, did)},
            "server_time": {"timestamp": int(now * 1000), "timezone_offset": east // 60}})

    async def websocket(self, request):
        did = self.known(request)
        if not did:
            return web.Response(status=403)
        if not hmac.compare_digest(request.headers.get("Authorization", ""), f"Bearer {token_for(self.secret, did)}"):
            self.log(f"[device {did}: refused, wrong token]")
            return web.Response(status=401)
        if request.headers.get("Protocol-Version", "1") != "1":
            self.log(f"[device {did}: refused, binary protocol {request.headers['Protocol-Version']} (only 1)]")
            return web.Response(status=400)
        ws = web.WebSocketResponse(max_msg_size=1 << 20)
        await ws.prepare(request)
        old = self.sessions.get(did)
        if old:
            await old.close()
        # The speaker's websocket handshake may send Host without the port (2026-12-06: the notify URL went to :80).
        self.music[did].host = f"{request.host.rsplit(':', 1)[0] if not request.host.endswith(']') else request.host}:{self.s.device_port}"
        session = DeviceSession(self, ws, did)
        self.sessions[did] = session
        try:
            await session.run()
        finally:
            if self.sessions.get(did) is session:
                del self.sessions[did]
        return ws

    def voice(self, text):
        """The spoken text at the speaker's rate, at voice_level (2026-12-07: answers were loud next to the music;
        music has its own level, chimes keep theirs)."""
        pcm, sr = self.tts.synthesize(text)
        return resample(pcm, sr, DOWN_RATE) * self.s.voice_level

    def deliver(self, did, notice):
        """A timer or reminder set on this speaker (runs on the timer thread)."""
        session = self.sessions.get(did)
        music = self.music.get(did)
        if not session and music is not None and music.streaming and (notice.alarm or speaks(notice)):
            # idle and playing music: said inside the music stream (a station that dropped, a timer)
            try:
                parts = ([chime(DOWN_RATE)] if notice.alarm else []) + \
                        ([self.voice(notice.text)] if speaks(notice) else [])
                if music.announce(np.concatenate(parts)):
                    self.log(f"[device {did}: said in the music stream: {notice.text}]")
                    return
            except Exception as e:
                self.log(f"[device {did}: could not say it in the music stream ({e})]")
        if session and self.loop:
            try:
                asyncio.run_coroutine_threadsafe(session.say(notice.text, alarm=notice.alarm, speak=speaks(notice)),
                                                 self.loop).result(timeout=120)
                return
            except Exception as e:
                self.log(f"[device {did}: could not say the notice ({e})]")
        self.log(f"[device {did} is not connected; saying it on the Mac: {notice.text}]")
        if notice.alarm:
            subprocess.run(["afplay", wav_path()])
        if speaks(notice):
            subprocess.run(["say", notice.text])


class DeviceSession:
    """One connection: from "Jarvis" until the conversation goes quiet."""

    def __init__(self, server, ws, did):
        self.srv, self.ws, self.id, s = server, ws, did, server.s
        self.source = SOURCE_PREFIX + did
        # The speaker's encoder (CELT) keeps its state between conversations. A decoder that starts new at each
        # connection mispredicts the first 20-30 ms: a loud burst at the start of every fresh wake but the first after
        # the speaker boots (2026-12-08, reproduced with libopus). One decoder per speaker stays in step with it.
        self.dec = (server.decoders.setdefault(did, Decoder(UP_RATE)) if s.keep_decoder else Decoder(UP_RATE))
        self.enc = Encoder(DOWN_RATE, FRAME_MS)
        self.seg = Segmenter(server.make_vad(), s.silence_ms / 1000, s.max_s)
        self.conv = server.assistant.conversation(self.source)
        self.deadline = time.time() + HELLO_S + s.no_speech_s
        self.process_lock, self.send_lock = asyncio.Lock(), asyncio.Lock()
        self.answer, self.stop_ev, self.cancel = None, asyncio.Event(), threading.Event()
        self.said, self.play_until, self.my_level, self.hello = [], 0.0, None, False
        self.wake_at, self.probed = None, False  # when the wake message came; whether the no-clip probe has run
        self.raw, self.raw_n, self.detect_ms = [], 0, None  # save_clips > 0: all audio of this connection, for the probe
        self.packets_to_log = 0  # after a wake message: describe the first few packets (diagnosing the stream-start burst)
        self.music = server.music[did]
        self.after_wake = False  # the next words may start with the speaker's own wake-word audio (old firmware)
        self.fresh = True        # the next words are said to me: a connection only opens after "Jarvis"
        self.contract, self.wake = 0, None  # wake contract version the speaker announced; its pending wake message
        self.spoke = False       # an answer was given on this connection (else a quiet close is a wake with no speech)
        self.followups = 0       # answers in a row to speech that did not start with "Jarvis"
        self.tried_resume = False
        self.reasked = False     # already said "Sorry, I didn't catch that" once in this conversation

    def log(self, m):
        self.srv.log(f"  [{self.id}] {m}")

    def metric(self, u, outcome, **extra):
        """One line per utterance in data/speaker_metrics.jsonl: how loud it was over the room, how sure Whisper was,
        what it heard and what came of it. No audio is kept. For comparing firmware builds day by day."""
        path = self.srv.s.speaker_metrics_file
        if not path:
            return
        row = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "device": self.id, "outcome": outcome,
               "heard": getattr(u, "raw", ""), "confidence": round(getattr(u, "conf", 0.0), 3),
               "level": round(u.level, 5), "noise": round(getattr(u, "noise", 0.0), 5),
               "voiced_s": round(u.voiced_s, 2), "length_s": round(len(u.audio) / UP_RATE, 2), **extra}
        if getattr(u, "guided", False):
            row["wake_guided"], row["wake_dropped"] = True, u.dropped
        self.save_clip(u, row)
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError as e:
            self.log(f"(metrics not written: {e})")

    def save_clip(self, u, row):
        """With save_clips = N: keep the last N utterance recordings (wav) in data/clips, named by time, outcome and
        confidence. Local diagnosis only; off by default."""
        n = self.srv.s.save_clips
        audio = getattr(u, "audio", None)
        if n <= 0 or audio is None:
            return
        try:
            import wave
            d = os.path.join(os.path.dirname(self.srv.s.speaker_metrics_file) or ".", "clips")
            os.makedirs(d, exist_ok=True)
            tag = re.sub(r"[^a-z0-9]+", "-", str(row["outcome"]).lower()).strip("-")
            name = f"{time.strftime('%m%d-%H%M%S')}_{tag}_c{row['confidence']}_l{row['level']}.wav"
            pcm = (np.clip(np.asarray(audio, np.float32), -1, 1) * 32767).astype("<i2")
            with wave.open(os.path.join(d, name), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(UP_RATE)
                w.writeframes(pcm.tobytes())
            old = sorted(f for f in os.listdir(d) if f.endswith(".wav"))
            for f in old[:-n]:
                os.remove(os.path.join(d, f))
        except Exception as e:  # never let a diagnostic stop a turn
            self.log(f"(clip not saved: {e})")

    async def send_json(self, msg):
        if not self.ws.closed:
            async with self.send_lock:
                await self.ws.send_str(json.dumps(msg))

    async def close(self):
        if not self.ws.closed:
            await self.ws.close()

    def answering(self):
        return self.answer is not None and not self.answer.done()

    # ----- the connection -----
    async def run(self):
        self.log("connected")
        watch = asyncio.create_task(self._idle_watch())
        try:
            async for msg in self.ws:
                if msg.type == WSMsgType.BINARY:
                    if self.hello:
                        self._audio(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    try:
                        await self._message(json.loads(msg.data))
                    except ValueError:
                        self.log(f"bad message: {msg.data[:80]!r}")
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            watch.cancel()
            await self._stop_answer()
            self.conv.close()
            self.log("disconnected")

    async def _message(self, m):
        kind = m.get("type")
        if kind == "hello":
            self.hello = True
            self.contract = int(m.get("wake_contract") or 0) if self.srv.s.wake_contract else 0
            if self.contract:
                self.log(f"wake contract {self.contract}: the speaker says where it detected the wake word")
            self.srv.assistant.on_wake(self.source)  # the connection is the wake (the firmware sends no "detect" now)
            self.deadline = time.time() + self.srv.s.no_speech_s  # "Jarvis" and then nothing: close after this
            await self.send_json({"type": "hello", "transport": "websocket", "session_id": uuid.uuid4().hex,
                                  "audio_params": {"format": "opus", "sample_rate": DOWN_RATE, "channels": 1,
                                                   "frame_duration": FRAME_MS}})
        elif kind == "wake" and self.contract:
            self.packets_to_log = 4
            self.detect_ms = float(m.get("detect_at_ms") or 0)
            self.wake_at, self.probed = time.time(), False
            self.wake = {"detect_ms": float(m.get("detect_at_ms") or 0), "word_ms": m.get("word_ms"),
                         "uptime_ms": m.get("uptime_ms")}
            if self.srv.s.wake_reach_back:
                self.seg.reach_back(int(self.wake["detect_ms"] * UP_RATE / 1000))
            if self.srv.s.vad_gain_after_wake != 1.0:
                n = int(self.wake["detect_ms"] * UP_RATE / 1000)
                self.seg.boost(self.srv.s.vad_gain_after_wake, n, n + int(self.srv.s.vad_gain_window_s * UP_RATE))
            self.log(f"wake at {self.wake['detect_ms']:.0f} ms in the stream (word {m.get('word_ms')} ms, "
                     f"speaker uptime {m.get('uptime_ms')} ms)")
        elif kind == "audio_gap" and self.contract:  # frames were dropped on the speaker: keep the positions true
            gap = int(float(m.get("ms") or 0) * UP_RATE / 1000)
            self.log(f"audio gap: {m.get('ms')} ms at {m.get('at_ms')} ms")
            for u in self.seg.feed(np.zeros(gap, np.float32), time.time()):
                asyncio.create_task(self._process(u))
        elif kind == "listen":
            state = m.get("state")
            if state == "detect":
                self.log(f"woke ({m.get('text', '')!r})")
                self.after_wake = self.fresh = True
                self.followups = 0
                self.srv.assistant.on_wake(self.source)
            elif state == "start":
                self.deadline = max(self.deadline, time.time() + self.srv.s.no_speech_s)
            elif state == "stop":  # manual listening mode: the speaker says where the question ends
                u = self.seg.flush()
                if u:
                    asyncio.create_task(self._process(u))
        elif kind == "abort":
            self.log(f"speaker interrupted the answer ({m.get('reason', '')})")
            await self._stop_answer()
            if m.get("reason") == "wake_word_detected":
                # "Jarvis" over an answer is a new wake (2026-12-06: its tail came through as "Jervis.", was answered,
                # taught memory a "son named Jervis", and the follow-up cap then ignored the next "Jarvis")
                self.after_wake = self.fresh = True
                self.followups = 0
                self.srv.assistant.on_wake(self.source)

    def _audio(self, packet):
        try:
            pcm = self.dec.decode(packet)
        except ValueError as e:
            self.log(f"bad audio frame ({e})")
            return
        if (self.srv.s.save_clips > 0 or self.srv.s.wake_rescue) and self.raw_n < 30 * UP_RATE:
            self.raw.append(pcm)
            self.raw_n += len(pcm)
        if self.packets_to_log > 0:
            self.packets_to_log -= 1
            n = 160  # 10 ms
            prof = [round(float(np.sqrt(np.mean(pcm[i:i + n] ** 2))) * 1000) for i in range(0, len(pcm) - n + 1, n)]
            self.log(f"(packet: {len(packet)} bytes, starts {bytes(packet[:4]).hex()}, {len(pcm)} samples, "
                     f"rms per 10 ms x1000 {prof})")
        for u in self.seg.feed(pcm, time.time()):
            asyncio.create_task(self._process(u))

    async def _idle_watch(self):
        while not self.ws.closed:
            await asyncio.sleep(0.2)
            if self.seg.in_speech or self.process_lock.locked() or self.answering():
                continue
            if (self.contract and self.wake and self.wake_at and not self.probed and self.srv.s.wake_rescue
                    and time.time() > self.wake_at + self.srv.s.wake_rescue_after_s):
                self.probed = True  # no clip has held the command yet: read the audio since the detection anyway
                await self.wake_rescue_probe()
                continue
            if time.time() > self.deadline:
                if not self.tried_resume:
                    self.log("conversation over (quiet)")
                    if not self.spoke and self.srv.s.save_clips > 0 and not self.probed:
                        await self.post_wake_probe()
                    if not self.spoke:  # woke, then nothing usable was said: counts false wakes
                        self.srv.assistant.event("wake_no_speech", None, "", self.source)
                else:  # the music hand-off was sent and the speaker never closed (blue light stuck, 2026-12-07)
                    self.log("the speaker ignored the music hand-off; closing")
                    self.srv.assistant.event("handoff_ignored", None, "", self.source)
                await self.finish()  # the first time this may hand off to the music and set a new deadline;
                # keep watching until the connection is really closed

    async def wake_rescue_probe(self):
        """wake_rescue: the speaker woke, but the voice detector made no clip that held a command. Read what came after
        the detection; if Whisper is sure enough and it stands above the room, treat it as the command."""
        s = self.srv.s
        try:
            audio = np.concatenate(self.raw) if self.raw else np.zeros(0, np.float32)
            start = int((self.detect_ms or 0) * UP_RATE / 1000)
            seg = audio[start:]
            if len(seg) < UP_RATE // 2:
                return
            noise = noise_floor(audio)
            ac = acoustic_speech_s(seg, WAKE_TOL_S, noise)
            raw, conf = await asyncio.to_thread(self.srv.stt.transcribe_scored, seg)
            ok = quiet_but_clear(raw, 0.0, conf, s, True, ac)
            self.log(f"(no clip after the wake; read the audio since the detection: {raw!r}, confidence {conf:.2f}, "
                     f"{ac:.2f} s above the room; {'kept' if ok else 'not kept'})")
            if s.save_clips > 0:
                self.save_clip(types.SimpleNamespace(audio=seg), {"outcome": "no clip, probed", "confidence": round(conf, 2),
                                                                  "level": round(float(np.sqrt(np.mean(seg ** 2))), 5)})
            if ok and self.wake:  # a clip may have taken the wake meanwhile
                level = level_after(seg, WAKE_TOL_S, noise) or float(np.sqrt(np.mean(seg ** 2)))
                self.srv.assistant.event("wake_rescue_probe", conf, raw[:120], self.source)
                u = Utterance(seg, ac, level, time.time(), start, start + len(seg))
                asyncio.create_task(self._process(u))
        except Exception as e:  # never let the rescue break the connection
            self.log(f"(wake rescue probe failed: {e})")

    async def post_wake_probe(self):
        """Diagnosis (save_clips > 0): a wake ended with no usable command. Is the command in the audio at all? Run
        Whisper over everything after the wake detection, keep it as a clip and log its loudness profile."""
        try:
            audio = np.concatenate(self.raw) if self.raw else np.zeros(0, np.float32)
            seg = audio[int((self.detect_ms or 0) * UP_RATE / 1000):]
            if len(seg) < UP_RATE // 2:
                return
            raw, conf = await asyncio.to_thread(self.srv.stt.transcribe_scored, seg)
            prof = [round(float(np.sqrt(np.mean(seg[i:i + 1600] ** 2))) * 1000) for i in range(0, min(len(seg), 80000), 1600)]
            self.log(f"(post-wake audio, {len(seg) / UP_RATE:.1f} s after the detection, rms per 100 ms x1000 {prof}; "
                     f"Whisper heard {raw!r}, confidence {conf:.2f})")
            self.save_clip(types.SimpleNamespace(audio=seg), {"outcome": "post-wake no clip", "confidence": round(conf, 2),
                                                              "level": round(float(np.sqrt(np.mean(seg ** 2))), 5)})
        except Exception as e:  # a diagnostic never stops the close
            self.log(f"(post-wake probe failed: {e})")

    async def finish(self):
        """The conversation is over: hand the speaker back to the music (it closes this connection), else close."""
        if not self.tried_resume:
            self.tried_resume = True
            if await self.music.resume(self):
                self.deadline = time.time() + HELLO_S  # if the speaker ignores the notify, close after this
                return
        await self.close()

    # ----- what was said -----
    async def _process(self, u):
        s = self.srv.s
        async with self.process_lock:
            talking_over = self.answering()
            if talking_over and u.voiced_s < BARGE_IN_S:
                return
            guided = False
            if self.contract and self.wake:
                detect_n = int(self.wake["detect_ms"] * UP_RATE / 1000)
                if u.voice_end_n <= detect_n + int(WAKE_TOL_S * UP_RATE):
                    # All of this clip is before the detection point: it is the wake word, or noise next to it
                    # (2026-12-07: its tail was read as "Perfect." and answered). Not sent to Whisper at all.
                    self.log("(the wake word itself, by its position; waiting for the question)")
                    self.metric(u, "wake word audio")
                    self.deadline = time.time() + s.no_speech_s
                    return
                guided = True
            t = time.time()
            words = []
            if guided and hasattr(self.srv.stt, "transcribe_words"):
                raw, conf, words = await asyncio.to_thread(self.srv.stt.transcribe_words, u.audio)
            else:
                raw, conf = await asyncio.to_thread(self.srv.stt.transcribe_scored, u.audio)
            if conf < REREAD_CONF:
                # Whisper sometimes samples garbage on a clip it reads fine the next time (2026-12-08: one invisible
                # character at -4.67; the same audio re-read gave "Turn on the kitchen light." at -0.95). Read once more
                # and keep the surer read.
                if guided and hasattr(self.srv.stt, "transcribe_words"):
                    raw2, conf2, words2 = await asyncio.to_thread(self.srv.stt.transcribe_words, u.audio)
                else:
                    raw2, conf2 = await asyncio.to_thread(self.srv.stt.transcribe_scored, u.audio)
                    words2 = []
                self.log(f"(re-read: {raw!r} at {conf:.2f} -> {raw2!r} at {conf2:.2f})")
                if conf2 > conf:
                    raw, conf, words = raw2, conf2, words2
            stt_s = time.time() - t
            save_clip(u, raw, conf)
            u.conf, u.raw, u.noise = conf, raw, noise_floor(u.audio)
            if guided:
                detect_s = self.wake["detect_ms"] / 1000 - u.start_n / UP_RATE
                text, dropped = (strip_wake_by_position(words, detect_s) if words else (raw, []))
                text = strip_wake(text, False)  # also an exact "Jarvis" Whisper stamped as later than it was
                after = level_after(u.audio, detect_s + WAKE_TOL_S, u.noise)
                if after is not None and after < u.level:  # never louder than measured: only "Jarvis" is taken out
                    self.log(f"(level {u.level:.4f} -> {after:.4f}: measured after the wake word)")
                    u.level = after
                self.log(f"(wake by position: detected {detect_s:.2f}s into the clip; dropped {dropped!r}"
                         f"{'' if words else '; no word times, used the text'})")
                u.guided, u.dropped = True, dropped
                self.wake = None  # this clip held the command: the wake is used up
                first, addressed = False, True
            else:
                first = self.after_wake
                text = strip_wake(raw, first)
                addressed = first or self.fresh or bool(WAKE_RE.match(raw))
            if first and len(text.split()) == 1 and u.voiced_s < ONE_WORD_S and not (STOP_RE.search(text) or parse(text)):
                # One short word straight after the speaker woke is its own wake-word audio, however Whisper spelled it
                # ("service", 2026-12-06): wait for the question instead of answering it.
                text = ""
            if talking_over and self.answering():
                if s.barge_in_needs_wake and not (guided or WAKE_RE.match(raw)):
                    self.log(f"(ignored while answering: {raw!r}; not addressed to me)")
                    self.metric(u, "ignored while answering")
                    return
                why = not_for_me(text, u.voiced_s, u.level, conf, self.my_level, s) or (
                    "our own voice" if echo_of(text, self.said) else "")
                if why:
                    self.log(f"(ignored while answering: {raw!r}; {why})")
                    self.metric(u, "ignored while answering")
                    return
                self.after_wake = self.fresh = False
                self.log(f"interrupted by {text!r}")
                await self._stop_answer()
                if STOP_RE.search(text) and len(text.split()) <= 3 and not (self.music.on and parse(text)):  # "stop music" is the radio's
                    self.deadline = time.time() + s.followup_s
                    return
            if not text:
                if raw:
                    self.log("heard the wake word; waiting for the question")
                    self.metric(u, "wake word only")
                    self.deadline = time.time() + s.no_speech_s
                return
            why = not_for_me(text, u.voiced_s, u.level, conf, self.my_level, s)
            ac = acoustic_speech_s(u.audio, detect_s + WAKE_TOL_S, u.noise) if guided else 0.0
            if why.startswith("only ") and addressed and quiet_but_clear(text, u.voiced_s, conf, s, guided, ac):
                self.log(f"(kept quiet speech: {raw!r}; {why}, but confidence {conf:.2f})")
                self.srv.assistant.event("quiet_rescue", conf, f"{raw[:120]} | voiced {u.voiced_s:.2f}s "
                                         f"level {u.level:.4f}", self.source)
                why = ""
            if why:
                self.log(f"(ignored: {raw!r}; {why})")
                self.metric(u, "ignored")
                return  # "said to me" stays for the next clip (2026-12-07: noise right after "Jarvis" used it up)
            self.after_wake = self.fresh = False
            if addressed and conf < s.min_confidence:
                # Whisper is guessing (soft speech: "Okay, sure. Don't forget to make it." at -1.42 for "turn off the
                # kitchen lights", 2026-12-06): ask once rather than answer a guess.
                if self.reasked:
                    self.log(f"(not sure again: {raw!r}; confidence {conf:.2f}); giving up")
                    self.metric(u, "not sure, gave up")
                    await self.finish()
                    return
                self.reasked = True
                self.log(f"(not sure: {raw!r}; confidence {conf:.2f}); asking again")
                self.metric(u, "not sure, asked again")
                self.fresh = True  # the repeat counts as said to me...
                self.my_level = u.level  # ...if about as loud as this: faint room noise is not the repeat ("Thank you." at 0.003)
                asyncio.create_task(self.say("Sorry, I didn't catch that."))  # say() marks itself as the answer
                return
            if addressed:
                self.followups = 0
            elif self.followups >= MAX_FOLLOWUPS:  # room chatter keeps a conversation going for ever otherwise
                self.log(f"(ignored: {raw!r}; {self.followups} answers without \"Jarvis\" already)")
                self.metric(u, "follow-up cap")
                await self.finish()
                return
            else:
                self.followups += 1
            self.my_level = u.level if self.my_level is None else max(self.my_level * 0.8, u.level)
            if END_RE.fullmatch(text.lower()) and not (self.music.on and parse(text)):  # "stop" with music on is the radio's
                self.log("ending the conversation")
                await self.finish()
                return
            self.log(f"You said: {text}  ({u.voiced_s:.2f}s of speech, level {u.level:.3f}, noise {u.noise:.4f}, "
                     f"confidence {conf:.2f})")
            self.answer = asyncio.create_task(self._answer(text, u, stt_s))

    # ----- answering -----
    async def _answer(self, text, u, stt_s):
        loop = asyncio.get_running_loop()
        self.stop_ev, self.cancel, self.said = asyncio.Event(), threading.Event(), []
        sentences, result = asyncio.Queue(), {}
        put = functools.partial(loop.call_soon_threadsafe, sentences.put_nowait)

        def work():
            try:
                result["r"] = self.srv.assistant.handle(text, self.conv, think=bool(THINK_RE.search(text)),
                                                        cancel=self.cancel, on_sentence=put)
            except Exception as e:  # Ollama down, search failed...: say so, keep the connection
                self.log(f"error: {type(e).__name__}: {e}")
                self.srv.assistant.event("error", None, f"{type(e).__name__}: {e}"[:300], self.source)
                put("Sorry, something went wrong.")
            finally:
                put(None)

        self.spoke = True
        await self.send_json({"type": "stt", "text": text})
        await self.send_json({"type": "tts", "state": "start"})
        threading.Thread(target=work, daemon=True).start()
        first = await self._stream(sentences, self.stop_ev)
        await self.send_json({"type": "tts", "state": "stop"})
        interrupted = self.stop_ev.is_set()
        self.deadline = max(time.time(), self.play_until) + self.srv.s.followup_s
        if not interrupted and self.music.on and (self.music.dirty or not self.music.streaming):
            await asyncio.sleep(max(0.0, self.play_until - time.time()) + 0.3)  # let the answer finish first
            if not self.ws.closed and not self.stop_ev.is_set():
                await self.music.resume(self)
        reply = result.get("r")
        self.metric(u, ("interrupted " if interrupted else "") + (reply.handled_by if reply else "error"),
                    tools=list(reply.tools) if reply else [])
        command = bool(reply) and reply.handled_by.startswith("command:")
        # A one-shot command (stop the music, a timer, lights) is done: close once it has been said, so the room
        # (a child talking nearby) is not answered as a follow-up. "Jarvis" starts the next one. The same for any
        # answer that did not ask you something (2026-12-07: a TV after the weather answer became the next question).
        if reply and not interrupted and not self.ws.closed and (
                command or self.srv.s.close_after_answer) and not asks_you(reply.text):  # "on or off?" waits
            await asyncio.sleep(max(0.0, self.play_until - time.time()) + 0.3)
            self.log("command done; closing the conversation" if command else "answered; closing the conversation")
            asyncio.create_task(self.finish())
        if reply:
            to_audio = first - u.last_voice_at if first else None
            self.log(f"[speech-to-text {stt_s:.2f}s | model first word {reply.first_word_s or 0:.2f}s | your last "
                     f"word -> voice sent {to_audio or 0:.2f}s{' | interrupted' if interrupted else ''}]")
            self.srv.assistant.record(reply, stt_s=stt_s, to_audio_s=to_audio,
                                      interrupted_by="talking over" if interrupted else None,
                                      level=u.level, noise=getattr(u, "noise", None),
                                      confidence=getattr(u, "conf", None), voiced_s=u.voiced_s)

    async def say(self, text, alarm=False, speak=True):
        """Say something unprompted (a timer ringing) once any answer has finished: the alarm sound first if it is
        an alarm (the same one as on the Mac), then the words unless this is a repeat ring."""
        while self.answering():
            await asyncio.sleep(0.2)
        q = asyncio.Queue()
        q.put_nowait(text)
        q.put_nowait(None)
        stop = self.stop_ev = asyncio.Event()
        self.answer = asyncio.current_task()
        await self.send_json({"type": "tts", "state": "start"})
        if alarm:
            await self._send(chime(DOWN_RATE), stop)
        if speak and not stop.is_set():
            await self._stream(q, stop)
        await self.send_json({"type": "tts", "state": "stop"})
        self.deadline = max(self.deadline, self.play_until + self.srv.s.followup_s)

    async def _stop_answer(self):
        """Cut the answer off now: stop making and sending voice (the speaker drops what it has once tts stop)."""
        if not self.answering():
            return
        self.cancel.set()
        self.stop_ev.set()
        if self.answer is not asyncio.current_task():
            try:
                await asyncio.wait_for(asyncio.shield(self.answer), 2.0)
            except (asyncio.TimeoutError, Exception):
                pass

    async def _stream(self, sentences, stop):
        """Sentences -> voice -> Opus frames to the speaker, paced to playback. The next sentence is made while
        this one is sent. Returns when the first frame went out (None if none did)."""
        audio_q = asyncio.Queue()

        async def make():
            try:
                while True:
                    text = await sentences.get()
                    if text is None or stop.is_set():
                        break
                    if not text.strip():  # a silent answer ("stop the music" is ""): nothing to say
                        continue
                    await audio_q.put((text, await asyncio.to_thread(self.srv.voice, text)))
            except Exception as e:  # the voice failed: end the answer rather than wait for it for ever
                self.log(f"voice error: {type(e).__name__}: {e}")
            finally:
                await audio_q.put(None)

        maker, first = asyncio.create_task(make()), None
        try:
            while True:
                item = await until(audio_q.get(), stop)
                if item is None:
                    return first
                text, pcm = item
                self.said.append(text)
                await self.send_json({"type": "tts", "state": "sentence_start", "text": text})
                sent, finished = await self._send(pcm, stop)
                first = first or sent
                if not finished:
                    return first
        finally:
            maker.cancel()

    async def _send(self, pcm, stop):
        """Audio -> Opus frames to the speaker, paced to playback. Returns (when the first frame went out or None,
        whether all of it was sent)."""
        first = None
        for frame in self.enc.frames(pcm):
            wait = self.play_until - LEAD_S - time.time()
            if wait > 0 and await until(asyncio.sleep(wait, True), stop) is None:
                return first, False
            if stop.is_set() or self.ws.closed:
                return first, False
            await self.ws.send_bytes(frame)
            first = first or time.time()
            self.play_until = max(self.play_until, time.time()) + FRAME_MS / 1000
        return first, True


def level_after(audio, start_s, noise, frame=800):
    """How loud the speech is from `start_s` on: the RMS of the 50 ms frames there that stand clearly above the room.
    With the wake contract this leaves out "Jarvis" itself, which is spoken louder than the command and was
    taught to the gate as the user's level (2026-12-08: 0.015 learned, the next clean command at 0.005 was
    dropped as "too quiet, probably someone else"). None when nothing there stands above the room."""
    a = np.asarray(audio, np.float32)[max(0, int(start_s * UP_RATE)):]
    n = len(a) // frame
    if n < 1:
        return None
    rms = np.sqrt(np.mean(a[:n * frame].reshape(n, frame) ** 2, axis=1))
    loud = rms[rms > 1.5 * max(noise, 1e-4)]
    return float(np.sqrt(np.mean(loud ** 2))) if len(loud) else None


def acoustic_speech_s(audio, start_s, noise, frame=800):
    """Seconds from `start_s` on that stand clearly above the room (50 ms frames over twice the noise floor): what the
    clip holds when the voice detector, which wants louder speech, counts almost none of a quiet command."""
    a = np.asarray(audio, np.float32)[max(0, int(start_s * UP_RATE)):]
    n = len(a) // frame
    if n < 1:
        return 0.0
    rms = np.sqrt(np.mean(a[:n * frame].reshape(n, frame) ** 2, axis=1))
    return float((rms > 2 * max(noise, 1e-4)).sum()) * frame / UP_RATE


def noise_floor(audio, frame=800):
    """The room under the voice: the quietest fifth of 50 ms frames (RMS). Each utterance has ~0.3 s before the speech
    and ~0.7 s after it, so this is the background, not the voice."""
    n = len(audio) // frame
    if n < 5:
        return 0.0
    rms = np.sqrt(np.mean(np.asarray(audio[:n * frame], np.float32).reshape(n, frame) ** 2, axis=1))
    return float(np.percentile(rms, 20))


CLIPS_DIR = os.environ.get("VOICELOOP_SAVE_CLIPS", "")  # diagnostics only: save what the speaker sends (off by default)


def asks_you(text):
    """The reply ended with a question to the user, so an answer without "Jarvis" is expected."""
    return (text or "").rstrip().rstrip("\"')”’ ").endswith("?")


def save_clip(u, text, conf):
    """With VOICELOOP_SAVE_CLIPS=<dir> set: each utterance as received, a 16 kHz WAV named by time, plus what Whisper
    heard. For finding out why speech is misheard; it records whatever is said near the speaker, so off unless asked."""
    if not CLIPS_DIR:
        return
    import wave
    os.makedirs(CLIPS_DIR, exist_ok=True)
    name = os.path.join(CLIPS_DIR, time.strftime("%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}")
    with wave.open(name + ".wav", "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(UP_RATE)
        w.writeframes((np.clip(u.audio, -1, 1) * 32767).astype(np.int16).tobytes())
    with open(name + ".txt", "w") as f:
        f.write(f"{text}\nconfidence {conf:.2f} level {u.level:.4f} voiced {u.voiced_s:.2f}s\n")


async def until(aw, stop):
    """The result of `aw`, or None as soon as `stop` is set."""
    task, stopped = asyncio.ensure_future(aw), asyncio.ensure_future(stop.wait())
    done, _ = await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
    if task in done:
        stopped.cancel()
        return task.result()
    task.cancel()
    return None


SLOW_WARM_S = 1.5  # a warm-up step slower than this means the Mac had swapped it out: worth a log line
BENCH_LOCK = os.path.join(config.HERE, "data", "bench.lock")  # tools/model_bench.py is testing another model


def benchmarking(path=None, max_age_s=6 * 3600):
    """While the model bench runs, warming the live model would throw the model under test out of memory. A lock
    older than the longest bench is stale (a crashed run) and is ignored."""
    path = path or BENCH_LOCK
    try:
        return time.time() - os.path.getmtime(path) < max_age_s
    except OSError:
        return False


def warm_once(server, assistant, stt, tts, log):
    """Whisper on a second of silence, the voice on two words (thrown away), one one-token model request with the
    real prompt and tools. Measured 2026-12-07: after a quiet night the Mac had swapped these out (32 GB, the model
    holds ~25), and the first command took 8 s to transcribe and the first answer 20 s. Skipped while a speaker is
    talking to us. Returns {step: seconds} or None if skipped."""
    if benchmarking():
        return None
    took = {}
    for name, step in (("whisper", stt.warm), ("voice", tts.warm), ("model", assistant.warm)):
        if server.sessions:
            return None
        t = time.time()
        try:
            step()
        except Exception as e:
            log(f"[keep-warm: {name} failed: {e}]")
            return None
        took[name] = time.time() - t
    if max(took.values()) > SLOW_WARM_S:
        log("[keep-warm: " + ", ".join(f"{k} {v:.1f}s" for k, v in took.items()) + " (had been swapped out)]")
    return took


def keep_warm(server, assistant, stt, tts, minutes, log, stop=None):
    stop = stop or threading.Event()
    while not stop.wait(minutes * 60):
        warm_once(server, assistant, stt, tts, log)


def main():
    from ..speech.stt import STT
    from ..speech.tts import TTS
    s = config.load()
    with_headset = "--with-headset" in sys.argv[1:]
    if not s.device_ids:
        print("No speakers allowed yet. Unknown speakers that connect are logged with their MAC; add it to "
              "device_ids in config.toml and restart.", flush=True)
    assistant = Assistant(s, log=lambda m: print(f"  {m}", flush=True))
    print("Loading (Whisper, voice, LLM)...", flush=True)
    stt, tts = STT(s.whisper, s.whisper_hint), TTS(s.tts, s.kokoro_voice, s.say_voice, s.kokoro_speed)
    stt.warm()
    tts.warm()
    server = DeviceServer(s, assistant, stt, tts)
    assistant.start()
    # Telegram runs here, in the one process with the assistant (2026-12-07: under the launchd service nothing else
    # started it, so messages to the bot went unanswered). The headset joining this assistant does not start it.
    from .telegram_bridge import start as start_telegram
    start_telegram(assistant, log=assistant.log)
    if s.keep_warm_min > 0:
        threading.Thread(target=keep_warm, args=(server, assistant, stt, tts, s.keep_warm_min, assistant.log),
                         daemon=True).start()
    if with_headset:
        from . import audio_io
        if audio_io.has_input():
            from .headset import Headset
            threading.Thread(target=Headset(s, assistant, stt, tts).run, daemon=True).start()
        else:
            print("No microphone found: running without the headset.", flush=True)
    print(f"Ready for speakers on port {s.device_port} (firmware CONFIG_OTA_URL: "
          f"http://<this Mac>:{s.device_port}{OTA_PATH}). Ctrl+C stops.", flush=True)
    try:
        web.run_app(server.app(), host=s.device_host, port=s.device_port, print=None, access_log=None)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
