"""Fake Xiaozhi speaker against the real server: real Whisper, Silero, Ollama, Kokoro and Opus, over the network.
Pre-registered 2026-11-29, before the first run. ALL must hold, and are not loosened after seeing results:
  1. Every hello is answered within 10 s (the speaker's limit).
  2. 10/10 questions answered correctly (the spoken answer, transcribed by Whisper, matches a fixed pattern).
     3 of them are said in one breath with the wake word ("Jarvis, what is ...").
  3. Median time from the last word of the question to the first voice frame received: 2.0 s or less.
  4. After an abort, tts stop arrives within 0.5 s and no voice frames come after it.
  5. Every reply is in protocol order: stt, tts start, voice, tts stop (no voice outside start..stop).
  6. After the last answer, the server closes the connection within followup_s + 1.5 s.
Not covered (needs the real speaker): echo from its own loudspeaker, the gap while it connects after "Jarvis".

Questions are spoken by macOS `say` (a different voice from the assistant's). Uses a throwaway database: your notes
and turn log are untouched. Run: .venv/bin/python tools/fake_device.py
"""
import asyncio
import json
import os
import re
import statistics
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

MAC, PORT = "02:00:00:00:00:01", 18765  # a locally administered (made-up) MAC
QUESTIONS = [
    ("Jarvis, what is two plus two?", r"\b(four|4)\b"),
    ("What is the capital of France?", r"paris"),
    ("Who wrote Romeo and Juliet?", r"shakespeare"),
    ("How many legs does a spider have?", r"\b(eight|8)\b"),
    ("Jarvis, what color is the sky on a clear day?", r"blue"),
    ("What day of the week comes after Monday?", r"tuesday"),
    ("What is the boiling point of water in Fahrenheit?", r"\b212\b|two hundred (and )?twelve"),
    ("How many minutes are in an hour?", r"\b(sixty|60)\b"),
    ("Jarvis, what is the largest planet in our solar system?", r"jupiter"),
    ("What is the opposite of hot?", r"\bcold\b"),
]
LONG = "Tell me a long story about a dragon who learns to bake bread."


def spoken(text):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "q.wav")
        subprocess.run(["say", "-v", "Samantha", "-o", path, "--file-format=WAVE", "--data-format=LEI16@16000", text],
                       check=True)
        with wave.open(path) as w:
            return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0


def last_voice_s(audio):
    loud = np.nonzero(np.abs(audio) > 0.02)[0]
    return (loud[-1] + 1) / 16000 if len(loud) else 0.0


async def conversation(http, question, abort_after=None, stay=False):
    """One wake-up: config, connect, hello, question, then silence until the reply ends (and the close, if stay)."""
    r = await http.post(f"http://127.0.0.1:{PORT}{device_ws.OTA_PATH}",
                        headers={"Device-Id": MAC, "Client-Id": "fake"}, json={})
    cfg = (await r.json())["websocket"]
    ws = await http.ws_connect(cfg["url"], headers={"Device-Id": MAC, "Client-Id": "fake", "Protocol-Version": "1",
                                                   "Authorization": f"Bearer {cfg['token']}"})
    t = time.time()
    await ws.send_str(json.dumps({"type": "hello", "version": 1, "transport": "websocket", "features": {"mcp": True},
                                  "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1,
                                                   "frame_duration": 60}}))
    hello_s = time.time() - t if json.loads((await ws.receive(timeout=15)).data)["type"] == "hello" else 99
    await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
    await ws.send_str(json.dumps({"type": "listen", "state": "start", "mode": "realtime"}))
    audio = spoken(question)
    voice_end, events, state = last_voice_s(audio), [], {"sent": 0.0, "done": False, "aborted": None}

    async def mic():  # the speaker's mic never stops in realtime mode: question, then silence
        frames = list(Encoder(16000, 60).frames(np.concatenate([audio, np.zeros(16000 * 30, np.float32)])))
        t0 = time.time()
        for i, f in enumerate(frames):
            if state["done"] or ws.closed:
                return
            await asyncio.sleep(max(0.0, t0 + i * 0.06 - time.time()))
            await ws.send_bytes(f)
            if (i + 1) * 0.06 >= voice_end and not state["sent"]:
                state["sent"] = time.time()

    sender = asyncio.create_task(mic())
    dec, voice = Decoder(24000), []
    while True:
        try:
            m = await ws.receive(timeout=40)
        except asyncio.TimeoutError:
            events.append(("timeout", time.time()))
            break
        if m.type == WSMsgType.BINARY:
            events.append(("audio", time.time()))
            voice.append(dec.decode(m.data))
            if abort_after and not state["aborted"] and sum(e == "audio" for e, _ in events) == 1:
                await asyncio.sleep(abort_after)
                state["aborted"] = time.time()
                await ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        elif m.type == WSMsgType.TEXT:
            j = json.loads(m.data)
            events.append((f"{j['type']}:{j.get('state', '')}", time.time()))
            if j == {"type": "tts", "state": "stop"} and not stay:
                break
        else:
            events.append(("closed", time.time()))
            break
    state["done"] = True
    sender.cancel()
    await ws.close()
    return {"hello_s": hello_s, "events": events, "voice_sent_at": state["sent"], "aborted": state["aborted"],
            "voice": np.concatenate(voice) if voice else np.zeros(0, np.float32)}


def in_order(events):
    seq = [e for e, _ in events if e not in ("tts:sentence_start",)]
    squashed = [e for i, e in enumerate(seq) if not (e == "audio" and i and seq[i - 1] == "audio")]
    return squashed[:4] == ["stt:", "tts:start", "audio", "tts:stop"]


def main():
    s = config.load()
    s.device_ids, s.device_port = [MAC], PORT
    s.device_secret_file = os.path.join(tempfile.mkdtemp(), "secret.txt")
    s.speaker_metrics_file = ""
    assistant = Assistant(s, db=DB(":memory:"), log=lambda m: None)
    stt, tts = STT(s.whisper), TTS(s.tts, s.kokoro_voice, s.say_voice)
    stt.warm()
    tts.warm()
    logs = []
    server = device_ws.DeviceServer(s, assistant, stt, tts, log=logs.append)
    assistant.start()
    runner_ready = threading.Event()

    def serve():
        async def go():
            r = web.AppRunner(server.app())
            await r.setup()
            await web.TCPSite(r, "127.0.0.1", PORT).start()
            runner_ready.set()
            await asyncio.Event().wait()
        asyncio.run(go())
    threading.Thread(target=serve, daemon=True).start()
    runner_ready.wait(10)

    async def all_tests():
        async with ClientSession() as http:
            rows = []
            for i, (q, pattern) in enumerate(QUESTIONS):
                r = await conversation(http, q, stay=(i == len(QUESTIONS) - 1))
                from voiceloop.frontends.device_ws import resample
                heard = stt.transcribe(resample(r["voice"], 24000, 16000)) if len(r["voice"]) else ""
                first = next((t for e, t in r["events"] if e == "audio"), None)
                wait = first - r["voice_sent_at"] if first and r["voice_sent_at"] else 99
                ok = bool(re.search(pattern, heard, re.I))
                rows.append((ok, wait, r, heard))
                print(f"{'OK ' if ok else 'BAD'} {wait:4.2f}s hello {r['hello_s']:.2f}s  {q}\n      heard: {heard[:110]!r}",
                      flush=True)
            a = await conversation(http, LONG, abort_after=1.0)
            return rows, a
    rows, a = asyncio.run(all_tests())

    stop_at = next((t for e, t in a["events"] if e == "tts:stop"), None)
    abort_s = stop_at - a["aborted"] if stop_at and a["aborted"] else 99
    after = [t for e, t in a["events"] if e == "audio" and stop_at and t > stop_at]
    last = rows[-1][2]["events"]
    last_stop = max(t for e, t in last if e == "tts:stop")
    closed = next((t for e, t in last if e == "closed"), None)
    close_s = closed - last_stop if closed else 99
    g = [all(r[2]["hello_s"] <= 10 for r in rows), all(r[0] for r in rows),
         statistics.median(r[1] for r in rows) <= 2.0, abort_s <= 0.5 and not after,
         all(in_order(r[2]["events"]) for r in rows) and in_order(a["events"]), close_s <= s.followup_s + 1.5]
    print(f"\n1. hello: slowest {max(r[2]['hello_s'] for r in rows):.2f}s (<= 10 s): {'PASS' if g[0] else 'FAIL'}")
    print(f"2. right: {sum(r[0] for r in rows)}/10: {'PASS' if g[1] else 'FAIL'}")
    waits = sorted(r[1] for r in rows)
    print(f"3. last word -> first voice: median {statistics.median(waits):.2f}s (<= 2.0 s), range "
          f"{waits[0]:.2f}-{waits[-1]:.2f}s: {'PASS' if g[2] else 'FAIL'}")
    print(f"4. abort -> tts stop {abort_s:.2f}s (<= 0.5 s), voice frames after stop: {len(after)}: "
          f"{'PASS' if g[3] else 'FAIL'}")
    print(f"5. protocol order: {'PASS' if g[4] else 'FAIL'}")
    print(f"6. closed {close_s:.2f}s after the last answer (<= {s.followup_s + 1.5:.1f} s): {'PASS' if g[5] else 'FAIL'}")
    print(f"\nVERDICT: {'PASS' if all(g) else 'FAIL'}")
    if not all(g):
        print("\nServer log:\n" + "\n".join(logs[-40:]))


if __name__ == "__main__":
    main()
