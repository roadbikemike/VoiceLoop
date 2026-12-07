"""Room-speaker scenarios end to end, without the founder: the real server (Whisper, Kokoro, Ollama, the radio skill,
Opus) against a fake speaker that behaves like the patched xiaozhi firmware as measured on the real board:
  - its websocket handshake sends Host WITHOUT the port (2026-12-06);
  - no wake-word audio and no "listen detect" (CONFIG_SEND_WAKE_WORD_DATA=n since 2026-12-06): the connection is the
    wake, and the live mic starts right after it; the mic streams continuously;
  - on {"type": "notify"} it closes the conversation and fetches the audio_url over HTTP, as the notify player does;
  - on the next "Jarvis" it stops that stream and opens a new conversation.
Voices: macOS `say`, through 16 kHz Opus, at the levels measured on the real speaker (~0.010; the other person 0.4x).
The radio's directory is replaced by one local test station (a recorded clip in data/test_audio/); everything else is
real. Home Assistant, web search, memory and Telegram are off; a throwaway database. Nothing in the house is touched.

Pre-registered 2026-12-06, before the first run. Each must hold; never loosened after seeing results:
  S1 "Jarvis, play Christmas music": a spoken reply; notify within 3 s of the reply's end; the stream answers 200 and
     gives 2 s of audio within 5 s, RMS above 0.01.
  S2 "Jarvis, turn it up" while it plays: the stream is restarted (notify within 3 s) and is at least 15% louder.
  S3 "Jarvis, what's playing?": the spoken reply names the station ("christmas"); the music comes back (notify within 3 s).
  S4 "Jarvis, stop the music": no notify; the server closes the conversation within 2.5 s of the reply's end.
  S5 "Jarvis, what is two plus two?" then another, quieter person talks 1 s after the reply: that person is not
     answered (one stt message only), and the conversation closes within followup_s + 1.5 s of the reply.
  S6 "Jarvis" alone, then silence: nothing is answered; the conversation closes within no_speech_s + 2 s of the end
     of the wake-word audio.
  S7 "Jarvis" alone while music plays, then silence: nothing is answered; the music comes back (notify) within
     no_speech_s + 2 s of the end of the wake-word audio.
  S8 a question, then three loud follow-ups without "Jarvis": at most 3 answers (the question and two follow-ups).
Not covered (needs the real speaker): hearing "Jarvis" over its own music, its echo cancellation, Whisper on the real
mic and room (garbled wake words such as "service", "Carver"), the real volume.
Run: .venv/bin/python tools/speaker_scenarios.py      (stop nothing else: it uses its own port)
"""
import asyncio
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

import numpy as np
from aiohttp import ClientSession, WSMsgType, web

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from voiceloop import config  # noqa: E402
from voiceloop.core import Assistant  # noqa: E402
from voiceloop.db import DB  # noqa: E402
from voiceloop.frontends import device_ws  # noqa: E402
from voiceloop.speech.opus import Decoder, Encoder  # noqa: E402
from voiceloop.speech.stt import STT  # noqa: E402
from voiceloop.speech.tts import TTS  # noqa: E402

MAC, PORT, RATE = "02:00:00:00:00:02", 18766, 16000
ME, OTHER = "Samantha", "Rocko (English (US))"
LEVEL = 0.010
STATION = "Test Christmas FM"


def say(text, voice=ME, level=LEVEL):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "a.wav")
        subprocess.run(["say", "-v", voice, "-o", p, "--file-format=WAVE", "--data-format=LEI16@16000", text], check=True)
        with wave.open(p) as w:
            a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
    voiced = a[np.abs(a) > 0.02 * np.max(np.abs(a))]
    return a * (level / (np.sqrt(np.mean(voiced ** 2)) + 1e-9))


def silence(s):
    return np.zeros(int(s * RATE), np.float32)


class FakeDirectory:
    def __init__(self, path):
        self.path = path

    def search(self, terms):
        return [{"name": STATION, "url": self.path, "tags": "christmas", "votes": 10, "bitrate": 128}]

    def suggest(self, query):
        return None


def ogg_packets(buf):
    """Complete Ogg pages at the start of buf -> (payloads, bytes used)."""
    out, i = [], 0
    while len(buf) - i >= 27 and buf[i:i + 4] == b"OggS":
        n = buf[i + 26]
        if len(buf) - i < 27 + n:
            break
        size = sum(buf[i + 27:i + 27 + n])
        if len(buf) - i < 27 + n + size:
            break
        out.append(bytes(buf[i + 27 + n:i + 27 + n + size]))
        i += 27 + n + size
    return out, i


class Speaker:
    """The patched firmware, as far as the server can tell."""

    def __init__(self, http, stt):
        self.http, self.stt = http, stt
        self.stream = None  # (task, stats dict) while "music" plays

    async def stop_music(self):
        if self.stream:
            self.stream[0].cancel()
            try:
                await self.stream[0]
            except BaseException:
                pass
            self.stream = None

    async def _play(self, url, stats):
        stats.update(status=None, audio=np.zeros(0, np.float32), started=time.time())
        async with self.http.get(url) as r:
            stats["status"] = r.status
            if r.status != 200:
                return
            buf, dec, seen, chunks = bytearray(), Decoder(24000), 0, []
            async for data in r.content.iter_any():
                buf += data
                packets, used = ogg_packets(buf)
                del buf[:used]
                for p in packets:
                    seen += 1
                    if seen > 2:  # after OpusHead and OpusTags
                        chunks.append(dec.decode(p))
                if chunks and "rms" not in stats:
                    a = np.concatenate(chunks)
                    if len(a) >= 24000 * 3:
                        stats["audio"] = a
                        stats["rms"] = float(np.sqrt(np.mean(a[24000:] ** 2)))  # skip the first second
                        stats["got_at"] = time.time()
                        chunks = []
                elif "rms" in stats:
                    chunks = []

    async def conversation(self, parts, other=None, other_after_s=1.0, follow=(), follow_gap_s=1.5, timeout=60):
        """'Jarvis' -> parts (audio pieces, in order) -> silence; `other` (audio) starts other_after_s after the
        first reply ends; `follow` (audio pieces) are said one by one, each follow_gap_s after a reply ends.
        Returns what happened."""
        await self.stop_music()  # the firmware stops the notify stream when it hears "Jarvis"
        r = await self.http.post(f"http://127.0.0.1:{PORT}{device_ws.OTA_PATH}",
                                 headers={"Device-Id": MAC, "Client-Id": "fake"}, json={})
        cfg = (await r.json())["websocket"]
        ws = await self.http.ws_connect(cfg["url"], headers={
            "Device-Id": MAC, "Client-Id": "fake", "Protocol-Version": "1", "Host": "127.0.0.1",
            "Authorization": f"Bearer {cfg['token']}"})
        await ws.send_str(json.dumps({"type": "hello", "version": 1, "transport": "websocket",
                                      "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1,
                                                       "frame_duration": 60}}))
        assert json.loads((await ws.receive(timeout=15)).data)["type"] == "hello"
        await ws.send_str(json.dumps({"type": "listen", "state": "start", "mode": "realtime"}))
        wake = np.zeros(0, np.float32)  # the wake word itself is not sent any more
        queue = [silence(0.2), *parts]
        later = asyncio.Queue()
        done = {"v": False}

        async def mic():
            enc, t0, i = Encoder(16000, 60), time.time(), 0
            pending = np.concatenate(queue)
            while not done["v"] and not ws.closed:
                while not later.empty():
                    pending = np.concatenate([pending, later.get_nowait()])
                frame = pending[:960] if len(pending) else np.zeros(960, np.float32)
                pending = pending[960:]
                if len(frame) < 960:
                    frame = np.concatenate([frame, np.zeros(960 - len(frame), np.float32)])
                for f in enc.frames(frame):
                    try:
                        await ws.send_bytes(f)
                    except Exception:
                        return
                i += 1
                await asyncio.sleep(max(0.0, t0 + i * 0.06 - time.time()))

        sender = asyncio.create_task(mic())
        wake_end = time.time() + len(wake) / RATE
        ev, voice, dec, follow = [], [], Decoder(24000), list(follow)
        result = {"events": ev, "notify": None, "closed_by_server": None, "stt": [], "replies": [],
                  "tts_stops": [], "wake_end": wake_end}
        end = time.time() + timeout
        other_sent = False

        async def after(delay, audio):
            await asyncio.sleep(delay)
            await later.put(audio)
        while time.time() < end:
            try:
                m = await ws.receive(timeout=end - time.time())
            except asyncio.TimeoutError:
                break
            now = time.time()
            if m.type == WSMsgType.BINARY:
                voice.append(dec.decode(m.data))
            elif m.type == WSMsgType.TEXT:
                j = json.loads(m.data)
                ev.append((j, now))
                if j.get("type") == "stt":
                    result["stt"].append(j["text"])
                elif j.get("type") == "tts" and j.get("state") == "start":
                    voice = []
                elif j.get("type") == "tts" and j.get("state") == "stop":
                    result["tts_stops"].append(now)
                    result["replies"].append(np.concatenate(voice) if voice else np.zeros(0, np.float32))
                    if other is not None and not other_sent:
                        other_sent = True
                        asyncio.create_task(after(other_after_s, other))
                    if follow:
                        asyncio.create_task(after(follow_gap_s, follow.pop(0)))
                elif j.get("type") == "notify":
                    result["notify"] = (j["audio_url"], now)
                    stats = {}
                    self.stream = (asyncio.create_task(self._play(j["audio_url"], stats)), stats)
                    result["stream"] = stats
                    break  # the firmware closes the conversation to play it
            else:
                result["closed_by_server"] = now
                break
        done["v"] = True
        sender.cancel()
        if not ws.closed:
            await ws.close()
        result["ended"] = time.time()
        return result

    def heard(self, audio):
        if not len(audio):
            return ""
        return self.stt.transcribe(device_ws.resample(audio, 24000, 16000))


async def wait_stream(spk, s=6.0):
    end = time.time() + s
    while time.time() < end and spk.stream and "rms" not in spk.stream[1]:
        await asyncio.sleep(0.1)
    return spk.stream[1] if spk.stream else {}


def main():
    clip = os.path.join("data", "test_audio", "music_christmas.npy")
    if not os.path.exists(clip):
        sys.exit("missing data/test_audio/music_christmas.npy (record one first)")
    tmp = tempfile.mkdtemp()
    station = os.path.join(tmp, "station.wav")
    a = np.load(clip)
    a = np.tile(a, 6)  # six minutes, so it does not end during the run
    with wave.open(station, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes())

    s = config.load()
    s.device_ids, s.device_port = [MAC], PORT
    s.device_secret_file = os.path.join(tmp, "secret.txt")
    s.speaker_metrics_file = s.device_reports_file = ""
    s.ha_url, s.mcp_url, s.use_tools, s.use_memory = "", "", False, False
    s.telegram_env = os.path.join(tmp, "none.env")
    s.db_path = os.path.join(tmp, "db.sqlite")
    assistant = Assistant(s, db=DB(s.db_path), log=lambda m: None)
    radio = next(x for x in assistant.skills if x.name == "radio")
    radio.directory = FakeDirectory(station)
    stt, tts = STT(s.whisper, s.whisper_hint), TTS(s.tts, s.kokoro_voice, s.say_voice, s.kokoro_speed)
    judge = STT(s.whisper)  # transcribes the replies to check them: no hint, so the hint's words can't help a check pass
    stt.warm()
    tts.warm()
    logs = []
    server = device_ws.DeviceServer(s, assistant, stt, tts, log=logs.append)
    assistant.start()
    ready = threading.Event()

    def serve():
        async def go():
            r = web.AppRunner(server.app())
            await r.setup()
            await web.TCPSite(r, "127.0.0.1", PORT).start()
            ready.set()
            await asyncio.Event().wait()
        asyncio.run(go())
    threading.Thread(target=serve, daemon=True).start()
    ready.wait(10)

    rows = []

    def check(name, ok, detail):
        rows.append((name, ok))
        print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)

    def notify_s(r):
        return r["notify"][1] - r["tts_stops"][-1] if r["notify"] and r["tts_stops"] else None

    async def run():
        async with ClientSession() as http:
            spk = Speaker(http, judge)
            # S1
            r = await spk.conversation([say("play Christmas music"), silence(1.0)])
            st = await wait_stream(spk)
            ns = notify_s(r)
            check("S1 play", bool(r["tts_stops"]) and ns is not None and ns <= 3 and st.get("status") == 200
                  and st.get("rms", 0) > 0.01 and st.get("got_at", 1e18) - r["notify"][1] <= 5,
                  f"stt {r['stt']}, notify {ns}, stream {st.get('status')} rms {st.get('rms')}")
            rms1 = st.get("rms", 0)
            # S2
            r = await spk.conversation([say("turn it up"), silence(1.0)])
            st = await wait_stream(spk)
            ns = notify_s(r)
            check("S2 louder", ns is not None and ns <= 3 and st.get("rms", 0) >= 1.15 * rms1,
                  f"stt {r['stt']}, notify {ns}, rms {rms1} -> {st.get('rms')}")
            # S3
            r = await spk.conversation([say("what's playing?"), silence(1.0)])
            said = spk.heard(r["replies"][0]) if r["replies"] else ""
            ns = notify_s(r)
            check("S3 what's playing", "christmas" in said.lower() and ns is not None and ns <= 3,
                  f"stt {r['stt']}, reply {said!r}, notify {ns}")
            await wait_stream(spk)
            # S7 (music is playing now)
            r = await spk.conversation([silence(1.0)], timeout=s.no_speech_s + 8)
            t = r["notify"][1] - r["wake_end"] if r["notify"] else None
            check("S7 lone Jarvis over music", not r["stt"] and t is not None and t <= s.no_speech_s + 2,
                  f"stt {r['stt']}, notify {None if t is None else round(t, 2)}s after the wake word")
            await wait_stream(spk)
            # S4
            r = await spk.conversation([say("stop the music"), silence(1.0)], timeout=20)
            last = r["tts_stops"][-1] if r["tts_stops"] else None
            closed = r["closed_by_server"]
            check("S4 stop", r["notify"] is None and last is not None and closed is not None and closed - last <= 2.5,
                  f"stt {r['stt']}, notify {r['notify']}, closed {None if not (closed and last) else round(closed - last, 2)}s after the reply")
            # S5
            r = await spk.conversation([say("What is two plus two?"), silence(1.0)],
                                       other=say("Come on, let's go to the park now, hurry up.", OTHER, LEVEL * 0.4),
                                       timeout=40)
            last = r["tts_stops"][0] if r["tts_stops"] else None
            closed = r["closed_by_server"]
            check("S5 other person", len(r["stt"]) == 1 and closed is not None and last is not None
                  and closed - last <= s.followup_s + 1.5,
                  f"stt {r['stt']}, closed {None if not (closed and last) else round(closed - last, 2)}s after the reply")
            # S6
            r = await spk.conversation([silence(1.0)], timeout=s.no_speech_s + 10)
            closed = r["closed_by_server"]
            t = closed - r["wake_end"] if closed else None
            check("S6 lone Jarvis", not r["stt"] and t is not None and t <= s.no_speech_s + 2,
                  f"stt {r['stt']}, closed {None if t is None else round(t, 2)}s after the wake word")
            # S8
            r = await spk.conversation([say("What is the capital of France?"), silence(1.0)],
                                       follow=[say("What about Spain?"), say("And Italy?"), say("And Germany?")],
                                       timeout=90)
            check("S8 chatter cap", len(r["stt"]) <= 3, f"stt {r['stt']}")
            await spk.stop_music()
    asyncio.run(run())
    ok = all(o for _, o in rows)
    print(f"\nVERDICT: {'PASS' if ok else 'FAIL'} ({sum(o for _, o in rows)}/{len(rows)})")
    if not ok:
        print("\nServer log (last 60):\n" + "\n".join(logs[-60:]))


if __name__ == "__main__":
    main()
