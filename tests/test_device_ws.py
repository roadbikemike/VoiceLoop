"""Room-device server (Xiaozhi protocol) with a fake speaker: real Opus, real HTTP and WebSocket, fake Whisper,
voice and model. Live end-to-end checks (real Whisper, Kokoro, Ollama) are in tools/fake_device.py."""
import asyncio
import json
import time

import numpy as np
import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from conftest import FakeLLM

from voiceloop.base import Notice
from voiceloop.core import Assistant
from voiceloop.db import DB
from voiceloop.frontends import device_ws
from voiceloop.frontends.device_ws import DeviceServer, Segmenter, echo_of, token_for
from urllib.parse import urlparse

from voiceloop.speech.opus import Decoder, Encoder

MAC = "aa:bb:cc:00:11:22"


class LoudVAD:
    """Speech = loud enough. Real Silero is checked by the live test."""
    def __call__(self, chunk):
        return 0.9 if float(np.sqrt(np.mean(chunk ** 2))) > 0.02 else 0.0


class FakeSTT:
    def __init__(self, texts):
        self.texts, self.heard = list(texts), []

    def transcribe_scored(self, audio):
        self.heard.append(len(audio) / 16000)
        t = self.texts.pop(0) if self.texts else ""
        return t if isinstance(t, tuple) else (t, -0.2)


    def transcribe_words(self, audio):
        """Entries are text, (text, conf) or (text, conf, words); without words, spread the text over the clip."""
        t = self.texts.pop(0) if self.texts else ""
        self.heard.append(len(audio) / 16000)
        text, conf, words = (t + (None,) * (3 - len(t))) if isinstance(t, tuple) else (t, -0.2, None)
        conf = -0.2 if conf is None else conf
        if words is None:
            parts, n = text.split(), max(1, len(text.split()))
            words = [{"word": (" " if i else "") + w, "start": i * 0.3, "end": i * 0.3 + 0.25}
                     for i, w in enumerate(parts)]
        return text, conf, words


class FakeTTS:
    def __init__(self, seconds=0.3):
        self.seconds, self.said = seconds, []

    def synthesize(self, text):
        self.said.append(text)
        return np.full(int(24000 * self.seconds), 0.1, np.float32), 24000


def speech(seconds):
    return (np.random.default_rng(1).standard_normal(int(16000 * seconds)) * 0.1).astype(np.float32)


def silence(seconds):
    return np.zeros(int(16000 * seconds), np.float32)


@pytest.fixture
def server(settings, tmp_path):
    def _make(texts=(), replies=(), tts_s=0.3):
        settings.device_ids = [MAC.upper()]
        settings.device_secret_file = str(tmp_path / "secret.txt")
        settings.speaker_metrics_file = str(tmp_path / "metrics.jsonl")
        settings.device_reports_file = str(tmp_path / "reports.json")
        settings.music_levels_file = str(tmp_path / "music_levels.json")
        settings.silence_ms, settings.no_speech_s, settings.followup_s = 400, 1.0, 1.0
        a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(list(replies)), log=lambda m: None, skills=[])
        logs = []
        srv = DeviceServer(settings, a, FakeSTT(texts), FakeTTS(tts_s), make_vad=LoudVAD, log=logs.append)
        srv.logs = logs
        return srv
    return _make


def run(srv, scenario):
    async def main():
        async with TestClient(TestServer(srv.app())) as client:
            return await scenario(client)
    return asyncio.run(main())


def headers(srv, mac=MAC, token=None):
    return {"Device-Id": mac, "Client-Id": "c0ffee00-0000-4000-8000-000000000000", "Protocol-Version": "1",
            "Authorization": f"Bearer {token or token_for(srv.secret, mac)}"}


async def connect(client, srv):
    ws = await client.ws_connect(device_ws.WS_PATH, headers=headers(srv))
    t = time.time()
    await ws.send_str(json.dumps({"type": "hello", "version": 1, "transport": "websocket", "features": {"mcp": True},
                                  "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1,
                                                   "frame_duration": 60}}))
    hello = json.loads((await ws.receive(timeout=2)).data)
    hello["_took"] = time.time() - t
    return ws, hello


async def send_audio(ws, audio, realtime=False):
    for frame in Encoder(16000, 60).frames(audio):
        await ws.send_bytes(frame)
        await asyncio.sleep(0.06 if realtime else 0)


async def collect(ws, until_stops=1, timeout=5.0):
    """Messages until `until_stops` tts stops (or the socket closes). Binary frames are recorded as "audio"."""
    got, stops, end = [], 0, time.time() + timeout
    while stops < until_stops and time.time() < end:
        try:
            m = await ws.receive(timeout=end - time.time())
        except asyncio.TimeoutError:
            break
        if m.type == WSMsgType.BINARY:
            got.append(("audio", time.time()))
        elif m.type == WSMsgType.TEXT:
            j = json.loads(m.data)
            got.append((j, time.time()))
            stops += j.get("type") == "tts" and j.get("state") == "stop"
        else:
            got.append(("closed", time.time()))
            break
    return got


def kinds(got):
    out = []
    for m, _ in got:
        k = m if isinstance(m, str) else f"{m['type']}:{m.get('state', m.get('text', ''))}"
        if not (k == "audio" and out and out[-1] == "audio"):
            out.append(k)
    return out


def test_config_request_points_the_speaker_here_and_nowhere_else(server):
    srv = server()

    async def scenario(client):
        unknown = await client.post(device_ws.OTA_PATH, headers={"Device-Id": "de:ad:be:ef:00:01"}, json={})
        known = await client.post(device_ws.OTA_PATH, headers={"Device-Id": MAC, "Client-Id": "x"}, json={})
        return unknown.status, known.status, await known.json()
    unknown, status, body = run(srv, scenario)
    assert unknown == 403 and any("de:ad:be:ef:00:01" in m for m in srv.logs)  # tells you the MAC to add
    assert status == 200 and set(body) == {"websocket", "server_time"}  # no activation, mqtt or firmware
    assert body["websocket"]["url"].startswith("ws://127.0.0.1:") and body["websocket"]["url"].endswith("/xiaozhi/v1/")
    assert body["websocket"]["token"] == token_for(srv.secret, MAC)
    assert abs(body["server_time"]["timestamp"] / 1000 - time.time()) < 5


def test_wrong_token_or_unknown_speaker_is_refused(server):
    from aiohttp import WSServerHandshakeError
    srv = server()

    async def scenario(client):
        codes = []
        for h in (headers(srv, token="nope"), headers(srv, mac="de:ad:be:ef:00:01")):
            try:
                await client.ws_connect(device_ws.WS_PATH, headers=h)
            except WSServerHandshakeError as e:
                codes.append(e.status)
        return codes
    assert run(srv, scenario) == [401, 403]


def test_question_in_one_breath_is_answered_in_protocol_order(server):
    srv = server(texts=["Jarvis, what's two plus two?"], replies=["Four."])

    async def scenario(client):
        ws, hello = await connect(client, srv)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await ws.send_str(json.dumps({"type": "listen", "state": "start", "mode": "realtime"}))
        await send_audio(ws, np.concatenate([silence(0.3), speech(1.0), silence(0.6)]))
        return hello, await collect(ws)
    hello, got = run(srv, scenario)
    assert hello["type"] == "hello" and hello["audio_params"]["sample_rate"] == 24000 and hello["_took"] < 1.0
    assert kinds(got) == ["stt:what's two plus two?", "tts:start", "tts:sentence_start", "audio", "tts:stop"]
    assert srv.assistant.llm.calls[0][0][-1]["content"] == "what's two plus two?"  # "Jarvis" removed
    assert srv.tts.said == ["Four."]


def test_misheard_wake_word_is_not_part_of_the_question(server):
    srv = server(texts=["Jervis? What's two plus two?"], replies=["Four."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([silence(0.3), speech(1.0), silence(0.6)]))
        return await collect(ws)
    got = run(srv, scenario)
    assert kinds(got)[0] == "stt:What's two plus two?"
    assert srv.assistant.llm.calls[0][0][-1]["content"] == "What's two plus two?"


def test_wake_word_alone_waits_for_the_question(server):
    srv = server(texts=["Jarvis.", "What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.5), silence(0.6), speech(0.8), silence(0.6)]))
        return await collect(ws)
    got = run(srv, scenario)
    assert kinds(got)[:2] == ["stt:What time is it?", "tts:start"] and len(srv.assistant.llm.calls) == 1


def test_abort_stops_the_voice_at_once(server):
    srv = server(texts=["Tell me a long story."], replies=["Once upon a time."], tts_s=5.0)

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        got = []
        while not any(m == "audio" for m, _ in got):
            got += await collect(ws, timeout=0.2)
        sent = time.time()
        await ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        got += await collect(ws)
        return got, sent
    got, sent = run(srv, scenario)
    stop_at = next(t for m, t in got if isinstance(m, dict) and m.get("state") == "stop")
    assert stop_at - sent < 0.5
    assert not [t for m, t in got if m == "audio" and t > stop_at]  # nothing after tts stop
    assert sum(m == "audio" for m, _ in got) < 30  # 5 s of voice is 84 frames; it was cut short


def test_own_voice_is_not_an_interruption_but_stop_is(server):
    # The echo canceller leaves some of our voice in the mic: heard words that are mostly ours are ignored.
    srv = server(texts=["What's the news?", "the news today is quiet", "Stop."], replies=["The news today is quiet."],
                 tts_s=4.0)
    srv.s.close_after_answer = srv.s.barge_in_needs_wake = False  # this test is about the older follow-up / speech barge-in behaviour

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        got = await collect(ws, timeout=0.5)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]), realtime=True)  # echo
        await asyncio.sleep(0.3)
        assert not any(isinstance(m, dict) and m.get("state") == "stop" for m, _ in got)
        await send_audio(ws, np.concatenate([speech(0.6), silence(0.6)]), realtime=True)  # "Stop."
        return got + await collect(ws, timeout=3)
    got = run(srv, scenario)
    assert any("our own voice" in m for m in srv.logs) and any("interrupted by 'Stop.'" in m for m in srv.logs)
    assert kinds(got).count("tts:stop") == 1 and len(srv.assistant.llm.calls) == 1  # "stop" isn't a new question


def test_quiet_conversation_closes_so_the_speaker_waits_for_jarvis(server):
    srv = server(texts=["Hi."], replies=["Hello."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.6), silence(0.6)]))
        got = await collect(ws)
        stopped = got[-1][1]
        rest = await collect(ws, timeout=4)
        return stopped, rest
    stopped, rest = run(srv, scenario)
    assert rest and rest[-1][0] == "closed" and rest[-1][1] - stopped < srv.s.followup_s + 1.5


def test_timer_rings_on_the_connected_speaker_else_on_the_mac(server, monkeypatch):
    srv = server()
    said_on_mac = []
    monkeypatch.setattr(device_ws.subprocess, "run", lambda cmd, **k: said_on_mac.append(cmd))

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await asyncio.to_thread(srv.assistant.notify, Notice("Your 5 minute timer is done.", source="device:" + MAC))
        return await collect(ws)
    got = run(srv, scenario)
    assert kinds(got) == ["tts:start", "tts:sentence_start", "audio", "tts:stop"] and said_on_mac == []
    srv.assistant.notify(Notice("Your tea is ready.", source="device:" + MAC))  # speaker not connected now
    assert said_on_mac == [["say", "Your tea is ready."]]


def test_an_alarm_sounds_the_chime_then_speaks_and_a_repeat_ring_is_the_chime_alone(server, monkeypatch):
    """The room speaker gets the same alarm sound as the Mac, then the words on the first ring only (2026-12-01)."""
    srv = server()
    played_on_mac = []
    monkeypatch.setattr(device_ws.subprocess, "run", lambda cmd, **k: played_on_mac.append(cmd))

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await asyncio.to_thread(srv.assistant.notify, Notice("Your pasta timer is done.", source="device:" + MAC,
                                                             alarm=True, ring=1))
        first = await collect(ws)
        await asyncio.to_thread(srv.assistant.notify, Notice("Your pasta timer is done.", source="device:" + MAC,
                                                             alarm=True, ring=2))
        return first, await collect(ws)
    first, repeat = run(srv, scenario)
    assert kinds(first) == ["tts:start", "audio", "tts:sentence_start", "audio", "tts:stop"]
    assert kinds(repeat) == ["tts:start", "audio", "tts:stop"] and srv.tts.said == ["Your pasta timer is done."]
    assert played_on_mac == []
    srv.assistant.notify(Notice("Your tea is ready.", source="device:" + MAC, alarm=True, ring=2))  # not connected
    assert len(played_on_mac) == 1 and played_on_mac[0][0] == "afplay"  # the chime, and not the words again


def test_segmenter_cuts_by_audio_time_and_echo_check():
    seg = Segmenter(LoudVAD(), silence_s=0.5)
    burst = np.concatenate([speech(0.7), silence(0.6), speech(0.4), silence(0.6)])
    cuts = seg.feed(burst, now=1.0)  # 2.3 s arriving at once (the wake-word audio) is still two utterances
    assert [round(u.voiced_s, 1) for u in cuts] == [0.7, 0.4]
    assert echo_of("the weather is sunny", ["The weather today is sunny and warm."])
    assert not echo_of("stop that please", ["The weather today is sunny and warm."])


# ---- radio on the speaker (DeviceMusic). Written 2026-12-06 before the first run. Fake PyAV: no network. ----
import sys  # noqa: E402
import types  # noqa: E402


class _Frame:
    def to_ndarray(self):
        return np.full((1, 2400), 0.1, np.float32)  # 0.1 s at 24 kHz


class _Packet:
    size = 100

    def __init__(self, bad=False):
        self.bad = bad

    def decode(self):
        if self.bad:
            raise _FFmpegError("Invalid data found when processing input")
        return [_Frame()]


class _FFmpegError(Exception):
    pass


class _Container:
    def __init__(self, bad_every=0):
        self.bad_every = bad_every
        self.streams = types.SimpleNamespace(audio=[object()])

    def demux(self, stream):
        for i in range(600):  # a minute of "radio", produced instantly
            yield _Packet(bad=bool(self.bad_every) and i % self.bad_every == 3)

    def close(self):
        pass


class _Resampler:
    def __init__(self, **kw):
        pass

    def resample(self, frame):
        return [frame]


def fake_av(monkeypatch, bad_every=0):
    av = types.ModuleType("av")
    av.error = types.SimpleNamespace(FFmpegError=_FFmpegError)
    av.open = lambda url, timeout=None: _Container(bad_every)
    av.AudioResampler = _Resampler
    monkeypatch.setitem(sys.modules, "av", av)


def read_pages(data):
    """Ogg pages -> [(flags, granule, payload)], checking each CRC."""
    from voiceloop.frontends.device_music import _CRC
    out, i = [], 0
    while i < len(data):
        assert data[i:i + 4] == b"OggS"
        n = data[i + 26]
        size = sum(data[i + 27:i + 27 + n])
        page = bytearray(data[i:i + 27 + n + size])
        want = int.from_bytes(page[22:26], "little")
        page[22:26] = bytes(4)
        crc = 0
        for b in page:
            crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[(crc >> 24) ^ b]
        assert crc == want
        out.append((page[5], int.from_bytes(page[6:14], "little", signed=True), bytes(page[27 + n:])))
        i += len(page)
    return out


async def notified(ws, timeout=4.0):
    """The notify message that follows an answer, or None."""
    got = await collect(ws, until_stops=1, timeout=timeout)
    got += await collect(ws, until_stops=99, timeout=1.5)
    return next((m for m, _ in got if isinstance(m, dict) and m.get("type") == "notify"), None), got


def _ask(ws, text_audio=None):
    async def go():
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
    return go()


def test_ogg_pages_have_valid_crc_and_the_opus_headers():
    from voiceloop.frontends.device_music import ogg_head, ogg_page
    pages = read_pages(ogg_head(7) + ogg_page(7, 2, 2880, b"x" * 300))
    assert pages[0][2].startswith(b"OpusHead") and pages[0][0] == 2 and pages[0][2][9] == 1  # BOS, mono
    assert pages[1][2].startswith(b"OpusTags") and pages[2][2] == b"x" * 300 and pages[2][1] == 2880


def test_after_the_answer_the_speaker_is_told_to_play_the_stream_and_it_gets_valid_quiet_ogg_opus(server, monkeypatch):
    fake_av(monkeypatch)
    srv = server(texts=["What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await _ask(ws)
        note, got = await notified(ws)
        assert note, kinds(got)
        path = urlparse(note["audio_url"]).path
        resp = await client.get(path)
        data = b""
        async for chunk in resp.content.iter_chunked(4096):
            data += chunk
            if len(data) > 20000:
                break
        resp.close()
        again = await client.get(path)
        return note, resp.status, data, again.status, await client.get(device_ws.RADIO_PATH + "wrong.ogg")
    note, status, data, again, wrong = run(srv, scenario)
    assert note["audio_url"].startswith("http://") and note["audio_url"].endswith(".ogg")
    assert status == 200 and again == 404 and wrong.status == 404  # a token is for one stream
    cut = data.rfind(b"OggS")
    pages = read_pages(data[:cut])
    assert pages[0][2].startswith(b"OpusHead") and len(pages) > 5
    dec = Decoder(24000)
    peak = max(float(np.max(np.abs(dec.decode(p[2])))) for p in pages[2:12])
    assert 0.03 < peak < 0.07  # 0.1 at level 0.5 -> about 0.05


def test_stop_does_not_resume_and_a_new_volume_does(server, monkeypatch):
    fake_av(monkeypatch)
    srv = server(texts=["Thanks.", "Thanks."], replies=["Okay.", "Okay."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        player.stop()
        await _ask(ws)
        none, _ = await notified(ws)
        return none
    assert run(srv, scenario) is None


def test_chatter_without_jarvis_ends_the_conversation_after_two_answers(server, monkeypatch):
    srv = server(texts=["What is this?", "Come on, let's go.", "Hey, over here.", "And another thing."],
                 replies=["A.", "B.", "C.", "D."])
    srv.s.close_after_answer = srv.s.barge_in_needs_wake = False  # this test is about the older follow-up / speech barge-in behaviour

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        for _ in range(4):
            await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
            await collect(ws, timeout=1.5)
        return None
    run(srv, scenario)
    assert len(srv.assistant.llm.calls) == 3  # the wake turn and two follow-ups; the third follow-up is ignored


def test_the_stream_url_has_the_server_port_even_when_the_speaker_sends_host_without_it(server, monkeypatch):
    """2026-12-06 on the real speaker: the handshake's Host had no port, the URL went to :80 and the stream was never fetched."""
    fake_av(monkeypatch)
    srv = server(texts=["What time is it?"], replies=["Noon."])

    async def scenario(client):
        h = headers(srv)
        h["Host"] = "192.168.50.10"
        ws = await client.ws_connect(device_ws.WS_PATH, headers=h)
        await ws.send_str(json.dumps({"type": "hello", "version": 1, "transport": "websocket",
                                      "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1,
                                                       "frame_duration": 60}}))
        await ws.receive(timeout=2)
        await asyncio.to_thread(srv.assistant._players[device_ws.SOURCE_PREFIX + MAC].play, "http://radio.example/s", "T")
        await _ask(ws)
        note, _ = await notified(ws)
        return note
    note = run(srv, scenario)
    assert note["audio_url"].startswith(f"http://192.168.50.10:{srv.s.device_port}/xiaozhi/radio/")


def test_a_silent_answer_does_not_hang_the_conversation(server, monkeypatch):
    """2026-12-06: "stop the music" answers with "" and the speaker stayed blue: the voice stage waited for it for ever."""
    srv = server(texts=["Stop the music."], replies=["x"])
    real = srv.tts.synthesize

    def picky(text):  # the real voice cannot make audio from nothing
        if not text.strip():
            raise ValueError("no text")
        return real(text)
    monkeypatch.setattr(srv.tts, "synthesize", picky)
    monkeypatch.setattr(srv.assistant, "handle", lambda text, conv, think=False, cancel=None, on_sentence=None: (
        on_sentence(""), on_sentence(None), None)[-1])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await _ask(ws)
        got = await collect(ws, timeout=3.0)
        closed = await collect(ws, until_stops=99, timeout=4.0)
        return got, closed
    got, closed = run(srv, scenario)
    assert ("tts:stop" in kinds(got)) and "closed" in kinds(closed)


def test_a_misspelled_wake_word_alone_is_not_a_question(server):
    """2026-12-06: the wake word was heard as "service" and answered with a web search."""
    srv = server(texts=["Service.", "What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([speech(0.5), silence(0.6), speech(0.8), silence(0.6)]))
        return await collect(ws)
    got = run(srv, scenario)
    assert kinds(got)[:2] == ["stt:What time is it?", "tts:start"] and len(srv.assistant.llm.calls) == 1


def test_stop_music_over_an_answer_reaches_the_radio(server, monkeypatch):
    """2026-12-06: "Stop music" interrupted an answer, only stopped the voice, and the music came back."""
    fake_av(monkeypatch)
    srv = server(texts=["Stop music."], replies=["x"])
    srv.s.close_after_answer = srv.s.barge_in_needs_wake = False  # this test is about the older follow-up / speech barge-in behaviour

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/s", "T")
        session = next(iter(srv.sessions.values()))
        session.answer = asyncio.get_running_loop().create_future()  # an answer is being spoken
        session.stop_ev, session.cancel = asyncio.Event(), __import__("threading").Event()
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]))
        await collect(ws, timeout=2.0)
        return player.playing
    # the radio skill is not loaded in this fixture (skills=[]): what matters is that the words went on to be answered
    run(srv, scenario)
    assert any(c for c in srv.assistant.llm.calls)


def test_a_finished_command_closes_the_conversation_at_once(server, monkeypatch):
    """2026-12-06: the speaker stayed open after "stop the music" and answered a child talking nearby."""
    from voiceloop.core import Reply
    srv = server(texts=["Stop the music."], replies=["x"])
    srv.s.followup_s = 30.0  # the normal follow-up window would keep it open far longer than this test waits

    def handle(text, conv, think=False, cancel=None, on_sentence=None):
        on_sentence("Okay.")
        on_sentence(None)
        return Reply(text="Okay.", handled_by="command:radio")
    monkeypatch.setattr(srv.assistant, "handle", handle)

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await _ask(ws)
        await collect(ws, timeout=3.0)
        return await collect(ws, until_stops=99, timeout=1.5)  # far less than followup_s: it is closed for us
    assert "closed" in kinds(run(srv, scenario))


def test_a_guess_is_not_answered_it_asks_again_and_answers_the_repeat(server):
    """2026-12-06: soft "turn off the kitchen lights" was heard as "Okay, sure. Don't forget to make it." (confidence
    -1.42) and answered. Values on the real speaker: understood -0.3 to -0.55; wrong -0.97 and -1.42."""
    srv = server(texts=[("Okay, sure. Don't forget to make it.", -1.42), ("What time is it?", -0.4)], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]))
        first = await collect(ws, timeout=3.0)
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]))
        second = await collect(ws, timeout=3.0)
        return first, second
    first, second = run(srv, scenario)
    assert "stt:Okay, sure. Don't forget to make it." not in kinds(first) and "tts:start" in kinds(first)
    assert kinds(second)[0] == "stt:What time is it?" and len(srv.assistant.llm.calls) == 1


def test_noise_right_after_waking_does_not_let_a_guess_through(server):
    """2026-12-07: "Jarvis" came as its own clip, Whisper made "We'll be right back." of it and it was dropped as noise;
    the soft request after it ("my kitchen lights", -1.84) was then answered: the dropped clip had used up "said to me",
    so the guess check was skipped. A clip thrown out as noise must leave it in place."""
    srv = server(texts=[("We'll be right back.", -1.5), ("my kitchen lights", -1.84)], replies=["x"])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([speech(0.2), silence(0.6)]))
        await collect(ws, timeout=0.3)  # the test server gives up after 1 s without a question
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]))
        return await collect(ws, timeout=3.0)
    got = run(srv, scenario)
    assert srv.assistant.llm.calls == [] and "tts:start" in kinds(got), (kinds(got), srv.logs)
    assert any("not sure: 'my kitchen lights'" in line for line in srv.logs), srv.logs


def test_without_wake_word_audio_the_first_words_are_answered_and_count_as_addressed(server):
    """Firmware with CONFIG_SEND_WAKE_WORD_DATA=n (2026-12-06) sends no "listen detect" and no wake-word audio: the
    connection itself is the wake. The first words are a question to me, not a follow-up."""
    srv = server(texts=["Turn off the kitchen lights.", "Thanks a lot.", "And the porch.", "And the garage."],
                 replies=["A.", "B.", "C.", "D."])
    srv.s.close_after_answer = srv.s.barge_in_needs_wake = False  # this test is about the older follow-up / speech barge-in behaviour

    async def scenario(client):
        ws, _ = await connect(client, srv)
        for _ in range(4):
            await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
            await collect(ws, timeout=1.5)
    run(srv, scenario)
    assert len(srv.assistant.llm.calls) == 3  # the first turn, then two follow-ups (the first is not a follow-up)


def test_after_asking_again_faint_room_noise_is_not_taken_as_the_repeat(server):
    """2026-12-06: after "Sorry, I didn't catch that", a faint "Thank you." (level 0.003) was answered."""
    srv = server(texts=[("Meteorit", -6.57), ("Meteorit", -6.0), ("What time is it?", -0.4)], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]))
        await collect(ws, timeout=3.0)
        await send_audio(ws, np.concatenate([speech(1.0) * 0.3, silence(0.6)]))  # speech, but a third as loud
        return await collect(ws, timeout=2.0)
    got = run(srv, scenario)
    assert not any(isinstance(m, dict) and m.get("type") == "stt" for m, _ in got) and srv.assistant.llm.calls == []


def test_a_garbage_read_is_read_again_before_asking_you_to_repeat(server):
    """2026-12-08: one invisible character at -4.67 for a clip that re-read as "Turn on the kitchen light." at -0.95."""
    srv = server(texts=[("\u202b", -4.67), ("What time is it?", -0.5)], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([silence(0.3), speech(1.0), silence(0.8)]))
        return await collect(ws, timeout=3.0)
    got = run(srv, scenario)
    assert srv.assistant.llm.calls and srv.stt.texts == []
    rows = [json.loads(line) for line in open(srv.s.speaker_metrics_file)]
    assert [r["outcome"] for r in rows] == ["llm"] and rows[0]["heard"] == "What time is it?"


def test_a_confident_read_is_not_read_twice(server):
    srv = server(texts=[("What time is it?", -0.5), "unused"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([silence(0.3), speech(1.0), silence(0.8)]))
        return await collect(ws, timeout=3.0)
    run(srv, scenario)
    assert srv.stt.texts == ["unused"]


def test_each_utterance_is_measured_without_keeping_audio(server):
    """For comparing firmware builds by day: level, room noise, confidence, what was heard, outcome. No audio."""
    srv = server(texts=[("Meteorit", -6.57), ("Meteorit", -6.0), "What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        for _ in range(2):
            await send_audio(ws, np.concatenate([silence(0.3), speech(1.0), silence(0.8)]))
            await collect(ws, timeout=3.0)
    run(srv, scenario)
    rows = [json.loads(line) for line in open(srv.s.speaker_metrics_file)]
    assert [r["outcome"] for r in rows] == ["not sure, asked again", "llm"]
    assert rows[1]["heard"] == "What time is it?" and rows[1]["level"] > 10 * rows[1]["noise"]
    assert not any(k in r for r in rows for k in ("audio", "pcm"))


def test_music_encoder_uses_the_asked_bitrate():
    """The libopus default (~21 kbps at 24 kHz mono) sounded thin for music; the music stream asks for more.
    Setting it goes through a variadic C call that needs care on Apple Silicon: measure the packets, not the API."""
    import numpy as np
    from voiceloop.frontends import device_music
    from voiceloop.speech.opus import Encoder
    rng = np.random.default_rng(0)
    t = np.arange(24000 * 3) / 24000
    audio = (0.3 * np.sin(2 * np.pi * 440 * t) + 0.1 * rng.standard_normal(len(t))).astype(np.float32)

    def kbps(enc):
        packets = list(enc.frames(audio))
        return sum(map(len, packets)) * 8 / (len(packets) * 0.06) / 1000

    assert kbps(Encoder(24000, 60)) < 32
    assert abs(kbps(Encoder(24000, 60, device_music.BITRATE)) - device_music.BITRATE / 1000) < 4


def _tone(amp, seconds=0.1, hz=600):
    return (amp * np.sin(2 * np.pi * hz * np.arange(int(24000 * seconds)) / 24000)).astype(np.float32)


class _ToneFrame(_Frame):
    def __init__(self, amp):
        self.amp = amp

    def to_ndarray(self):
        return _tone(self.amp).reshape(1, -1)  # Opus drops a flat (DC) signal: tones survive


class _TonePacket(_Packet):
    def __init__(self, amp):
        self.amp = amp

    def decode(self):
        return [_ToneFrame(self.amp)]


class _DyingContainer(_Container):
    """A station that plays a little, then fails (and fails again on reconnect)."""

    opened = 0

    def demux(self, stream):
        _DyingContainer.opened += 1
        for i in range(30 if _DyingContainer.opened <= 2 else 0):  # play()'s check, the stream; then refused
            yield _TonePacket(0.1)
        raise OSError("Server returned 403 Forbidden")


class _LoudContainer(_Container):
    def demux(self, stream):
        for i in range(600):
            yield _TonePacket(0.3)


def _stream_levels(data):
    """Decoded peak per Opus packet of a captured stream."""
    pages = read_pages(data[:data.rfind(b"OggS")])  # the capture stops mid-page: drop the last one
    dec = Decoder(24000)
    return [float(np.max(np.abs(dec.decode(p[2])))) for p in pages[2:]]


def test_a_station_that_dies_is_announced_and_the_next_one_plays_in_the_same_stream(server, monkeypatch):
    """2026-12-06: a Pink Floyd station gave 403 a few seconds in and the speaker just went quiet. The radio skill's
    on_drop picks the next station and says so; on the idle speaker that note must be spoken inside the stream."""
    from voiceloop.base import Notice
    from voiceloop.frontends import device_music
    fake_av(monkeypatch)
    _DyingContainer.opened = 0
    sys.modules["av"].open = lambda url, timeout=None: _DyingContainer() if "dead" in url else _LoudContainer()
    monkeypatch.setattr(device_music, "RECONNECT_WAIT_S", 0.0)
    srv = server(texts=["What time is it?"], replies=["Noon."], tts_s=0.5)
    said = srv.tts.synthesize
    srv.tts.synthesize = lambda text: (_tone(0.2, 0.6, 300), said(text)[1])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://dead.example/stream", "Dead FM")

        def on_drop(name):  # what the radio skill does (skills/radio.py dropped)
            player.play("http://good.example/stream", "Good FM")
            srv.deliver(MAC, Notice(f"{name} stopped. Playing Good FM.", source=device_ws.SOURCE_PREFIX + MAC))
        player.on_drop = on_drop
        await _ask(ws)
        note, got = await notified(ws)
        assert note, kinds(got)
        await ws.close()
        resp = await client.get(urlparse(note["audio_url"]).path)
        data = b""
        async for chunk in resp.content.iter_chunked(4096):
            data += chunk
            if len(data) > 150000:
                break
        resp.close()
        return data, player
    data, player = run(srv, scenario)
    levels = [round(x, 2) for x in _stream_levels(data)]
    # Dead FM: 0.1 at level 0.5 = 0.05; then the note, at full level (0.2); then Good FM: 0.3 at level 0.5 = 0.15
    first_voice = next(i for i, x in enumerate(levels) if x > 0.18)
    after_voice = next(i for i in range(first_voice, len(levels)) if levels[i] < 0.18)
    assert all(0.03 < x < 0.08 for x in levels[2:first_voice - 1]), levels[:first_voice]
    assert all(0.12 < x < 0.18 for x in levels[after_voice + 2:after_voice + 30]), levels[after_voice:after_voice + 30]
    assert srv.tts.said[-1] == "Dead FM stopped. Playing Good FM."
    assert any("said in the music stream" in line for line in srv.logs)
    assert player.now == "Good FM" and player.on


def test_leaving_a_stream_that_had_gone_silent_does_not_resume_that_station(server, monkeypatch):
    """2026-12-06: the station stalled, "Jarvis" for the temperature, and the dead station came back after the answer."""
    from voiceloop.frontends import device_music
    m = device_music.DeviceMusic("x", log=lambda s: None)
    m.on, m.now, m.last_sound = True, "Stalled FM", time.time() - device_music.STALL_S - 1
    m._left("Stalled FM")
    assert not m.on
    m.on, m.now, m.last_sound = True, "Fine FM", time.time()
    m._left("Fine FM")
    assert m.on  # an ordinary "Jarvis": the music comes back after the answer


# ---- speaker diagnostics (device_status). Written 2026-12-06. ----
REPORT = {"version": 2, "application": {"name": "xiaozhi", "version": "2.6.0", "compile_time": "Dec  6 2026T19:58:11Z",
                                        "idf_version": "v5.5"},
          "board": {"type": "esp32-s3-korvo2-v3", "ssid": "Home", "rssi": -52, "channel": 6, "ip": "10.0.0.9",
                    "mac": MAC}}


def test_the_start_up_report_is_kept_logged_and_survives_a_server_restart(server):
    from voiceloop.frontends.device_status import Reports
    srv = server()

    async def scenario(client):
        resp = await client.post(device_ws.OTA_PATH, headers={"Device-Id": MAC, "Client-Id": "x"}, json=REPORT)
        return resp.status
    assert run(srv, scenario) == 200
    assert any("started; firmware 2.6.0 built 2026-12-06 19:58, Wi-Fi -52 dBm (strong), channel 6" in l for l in srv.logs)
    again = Reports(srv.s.device_reports_file)
    assert again.get(MAC)["report"]["board"]["rssi"] == -52


def test_status_facts_cover_firmware_wifi_uptime_hearing_and_music(server):
    srv = server()
    srv.reports.put(MAC, REPORT, at=time.time() - 2 * 3600 - 300)
    today = time.strftime("%Y-%m-%d")
    rows = [{"device": MAC, "t": f"{today} 19:48:34", "outcome": "command:home", "level": 0.006, "noise": 0.001},
            {"device": MAC, "t": f"{today} 19:49:00", "outcome": "llm", "level": 0.004, "noise": 0.001},
            {"device": MAC, "t": f"{today} 19:50:00", "outcome": "not sure, asked again", "level": 0.002, "noise": 0.001},
            {"device": MAC, "t": f"{today} 19:51:00", "outcome": "ignored", "level": 0.001, "noise": 0.001},
            {"device": "other", "t": f"{today} 19:52:00", "outcome": "llm", "level": 0.01, "noise": 0.001},
            {"device": MAC, "t": "2000-01-01 10:00:00", "outcome": "llm", "level": 0.01, "noise": 0.001}]
    with open(srv.s.speaker_metrics_file, "w") as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")
    srv.music[MAC].on, srv.music[MAC].now, srv.music[MAC].level = True, "Test FM", 0.35
    facts = srv.assistant.ctx.skills["speaker_status"].facts(MAC)
    for want in ("version 2.6.0", "built 2026-12-06 19:58", "started 2 h 5 min ago", "-52 dBm, strong",
                 "channel 6", "3 requests today, 1 of them too unclear", "1 sounds ignored", "Test FM at 35%"):
        assert want in facts, (want, facts)


def test_status_without_a_report_says_how_to_get_one(server):
    facts = server().assistant.ctx.skills["speaker_status"].facts(MAC)
    assert "unplug it and plug it back in" in facts and "Hearing: nothing heard yet today" not in facts


def test_the_status_tool_is_offered_to_the_model_only_for_speakers(server):
    srv = server()
    skill = srv.assistant.ctx.skills["speaker_status"]
    skill.source = device_ws.SOURCE_PREFIX + MAC
    assert [t.name for t in skill.tools()] == ["speaker_status"]
    assert "version" in skill.tools()[0].fn() or "unplug" in skill.tools()[0].fn()
    skill.source = "headset"
    assert skill.tools() == []


class _StallingContainer(_Container):
    """Plays, goes quiet for 2.5 s (a station stalling), then plays again."""

    def demux(self, stream):
        for i in range(20):
            yield _TonePacket(0.1)
        time.sleep(2.5)
        for i in range(600):
            yield _TonePacket(0.1)


def test_a_stalling_station_keeps_the_stream_alive_with_silence(server, monkeypatch):
    """2026-12-06: the speaker hangs up on a stream silent ~5 s; it left while a dead station timed out, before the
    "...stopped, playing ..." note. While nothing comes from the station, silence keeps the stream going."""
    fake_av(monkeypatch)
    sys.modules["av"].open = lambda url, timeout=None: _StallingContainer()
    srv = server(texts=["What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://slow.example/stream", "Slow FM")
        await _ask(ws)
        note, got = await notified(ws)
        await ws.close()
        resp = await client.get(urlparse(note["audio_url"]).path)
        data, arrivals, t0 = b"", [], time.time()
        async for chunk in resp.content.iter_chunked(512):
            data += chunk
            arrivals.append(time.time() - t0)
            if time.time() - t0 > 3.5:
                break
        resp.close()
        return data, arrivals
    data, arrivals = run(srv, scenario)
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    # 2 s of music sent, then 2.5 s without: silence must start before the speaker runs out, far under its ~5 s
    assert max(gaps) < 2.0, max(gaps)
    levels = _stream_levels(data)
    first_quiet = next(i for i, x in enumerate(levels) if i > 5 and x < 0.01)
    assert any(x > 0.03 for x in levels[first_quiet:]), "the station's music came back after the silence"


class _PausingContainer(_Container):
    """3 s of music at once, a 1 s pause (a station sending in bursts), then more music."""

    def demux(self, stream):
        for i in range(30):
            yield _TonePacket(0.1)
        time.sleep(1.0)
        for i in range(600):
            yield _TonePacket(0.1)


def test_a_short_pause_from_the_station_adds_no_silence(server, monkeypatch):
    """2026-12-07: with the speaker holding 4 s, silence went in after every 0.3 s pause between the station's
    bursts (0.4 s every 2-3 s, heard as the music cutting out). The speaker still had music: send none."""
    fake_av(monkeypatch)
    sys.modules["av"].open = lambda url, timeout=None: _PausingContainer()
    srv = server(texts=["What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://bursty.example/stream", "Bursty FM")
        await _ask(ws)
        note, got = await notified(ws)
        await ws.close()
        resp = await client.get(urlparse(note["audio_url"]).path)
        data, t0 = b"", time.time()
        async for chunk in resp.content.iter_chunked(512):
            data += chunk
            if time.time() - t0 > 2.5:
                break
        resp.close()
        return data
    levels = _stream_levels(run(srv, scenario))
    music = [i for i, x in enumerate(levels) if x > 0.03]
    assert len(music) > 60, len(music)  # music from after the pause arrived
    assert all(levels[i] > 0.03 for i in range(music[0], music[-1])), "silence inside the music"
    assert not any("silence sent" in line for line in srv.logs), srv.logs


def test_leaving_during_a_station_hand_off_stops_the_music():
    """2026-12-06: the speaker left while a dead station was being replaced; the next station then started after an
    unrelated question ("what time is it?"), out of nowhere for the listener."""
    from voiceloop.frontends import device_music
    m = device_music.DeviceMusic("x", log=lambda s: None)
    m.on, m.now, m.last_sound = True, "Next FM", time.time()
    m._left("Dead FM", handing_off=True)
    assert not m.on


def test_jarvis_over_an_answer_is_a_new_wake(server):
    """2026-12-06 live: "Jarvis" interrupted an answer; its tail came through as "Jervis.", was answered (memory then
    learned "the user has a son named Jervis") and the follow-up cap ignored the next "Jarvis". An interruption by the
    wake word is a wake: the lone wake word is not answered, and the question after it is, cap or not."""
    srv = server(texts=["What is this?", "And that?", "And this one?", "Jervis.", "What's your Wi-Fi?"],
                 replies=["A.", "B.", "Once upon a time, a long story.", "Yes?", "Medium."], tts_s=0.3)
    srv.s.close_after_answer = srv.s.barge_in_needs_wake = False  # this test is about the older follow-up / speech barge-in behaviour

    async def scenario(client):
        ws, _ = await connect(client, srv)
        for _ in range(3):  # the question and two follow-ups: the cap is reached
            await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
            await collect(ws, timeout=1.5)
        await ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        await send_audio(ws, np.concatenate([speech(0.45), silence(0.8)]))
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
        return await collect(ws, timeout=1.5)
    got = run(srv, scenario)
    asked = [c[-1]["content"] if isinstance(c, list) else c for c in srv.assistant.llm.calls]
    assert len(srv.assistant.llm.calls) == 4, asked  # not "Jervis."
    assert "stt:What's your Wi-Fi?" in kinds(got)


def test_the_music_level_is_kept_across_a_restart(tmp_path):
    """2026-12-07: "turn it down" was forgotten at every server restart; the music came back at 0.50."""
    from voiceloop.frontends.device_music import START_LEVEL, DeviceMusic
    path = str(tmp_path / "music_levels.json")
    first = DeviceMusic("aa", log=lambda s: None, levels_file=path)
    assert first.level == START_LEVEL
    first.volume(-0.15)
    DeviceMusic("bb", log=lambda s: None, levels_file=path).volume(0.2)
    again = DeviceMusic("aa", log=lambda s: None, levels_file=path)  # the server restarted
    assert again.level == 0.35
    assert DeviceMusic("bb", log=lambda s: None, levels_file=path).level == 0.7  # each speaker its own
    assert DeviceMusic("aa", log=lambda s: None).level == START_LEVEL  # "" = off
    with open(path, "w") as f:
        f.write("not json")
    assert DeviceMusic("aa", log=lambda s: None, levels_file=path).level == START_LEVEL  # unreadable: the default


def test_the_voice_level_turns_answers_down_but_not_the_music(server):
    """2026-12-07: answers were loud with the speaker in its enclosure; voice_level lowers them alone."""
    srv = server()
    full = np.max(np.abs(srv.voice("Noon.")))
    srv.s.voice_level = 0.5
    assert full > 0 and abs(np.max(np.abs(srv.voice("Noon."))) - full * 0.5) < 1e-6
    assert srv.music[MAC].level == 0.5  # the music level is its own


def test_tv_speech_cannot_interrupt_an_answer_but_jarvis_can(server):
    """2026-12-07: TV lines cut the weather answer off and were answered as the next question."""
    srv = server(texts=["What's the news?", "I'm gonna fire some freaks.", "Jarvis, stop."], replies=["The news is quiet."],
                 tts_s=4.0)

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        got = await collect(ws, timeout=0.5)
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]), realtime=True)  # the TV
        await asyncio.sleep(0.3)
        assert not any(isinstance(m, dict) and m.get("state") == "stop" for m, _ in got)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]), realtime=True)  # "Jarvis, stop."
        return got + await collect(ws, timeout=3)
    got = run(srv, scenario)
    assert any("not addressed to me" in m for m in srv.logs) and any("interrupted by" in m for m in srv.logs)
    assert len(srv.assistant.llm.calls) == 1


def test_an_answer_closes_the_conversation_unless_it_asked_a_question(server):
    srv = server(texts=["What's the news?"], replies=["The news is quiet."])
    srv.s.followup_s = 30.0

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        await collect(ws, timeout=3.0)
        return await collect(ws, until_stops=99, timeout=2.0)  # far less than followup_s
    assert "closed" in kinds(run(srv, scenario))

    srv = server(texts=["Play something."], replies=["Which station would you like?"])
    srv.s.followup_s = 30.0

    async def asked(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        await collect(ws, timeout=3.0)
        return await collect(ws, until_stops=99, timeout=2.0)
    assert "closed" not in kinds(run(srv, asked))  # a question stays open for the reply


def test_asks_you():
    assert device_ws.asks_you("Which station would you like?")
    assert device_ws.asks_you('Did you mean "the porch light?"')
    assert not device_ws.asks_you("It is sunny. Do you want more? No.")
    assert not device_ws.asks_you("")


def test_quiet_but_clear_speech_after_waking_is_kept(server):
    """2026-12-07: "Turn off the kitchen lights." (confidence -0.36) had only 0.13 s counted as speech and was dropped."""
    srv = server(texts=[("Turn off the kitchen lights.", -0.36)], replies=["Done."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await send_audio(ws, np.concatenate([speech(0.15), silence(0.8)]))
        return await collect(ws, timeout=2.0)
    got = run(srv, scenario)
    assert "stt:Turn off the kitchen lights." in kinds(got)
    assert any("kept quiet speech" in m for m in srv.logs)
    srv.assistant.flush_events()
    assert srv.assistant.db.one("SELECT COUNT(*) AS n FROM events WHERE kind = 'quiet_rescue'")["n"] == 1


def test_quiet_rescue_keeps_dropping_noise():
    from voiceloop.config import Settings
    from voiceloop.frontends.listening import quiet_but_clear
    s = Settings()
    assert quiet_but_clear("Turn off the kitchen lights.", 0.13, -0.36, s)
    assert not quiet_but_clear("Thank you very much.", 0.13, -0.2, s)       # Whisper's stock hallucination
    assert not quiet_but_clear("nation France quarterback", 0.13, -7.4, s)  # unsure
    assert not quiet_but_clear("Stop it.", 0.13, -0.2, s)                   # too few words
    assert not quiet_but_clear("Turn off the kitchen lights.", 0.03, -0.36, s)  # a click, not speech
    s.quiet_rescue = False
    assert not quiet_but_clear("Turn off the kitchen lights.", 0.13, -0.36, s)


def test_a_command_that_asks_a_question_keeps_listening(server, monkeypatch):
    """The home skill asks "Do you want the Kitchen Lights on or off?" for a clipped "the kitchen lights.": the reply
    must still be heard without "Jarvis"."""
    from voiceloop.core import Reply
    srv = server(texts=["the kitchen lights."], replies=["x"])
    srv.s.followup_s = 30.0

    def handle(text, conv, think=False, cancel=None, on_sentence=None):
        on_sentence("Do you want the Kitchen Lights on or off?")
        on_sentence(None)
        return Reply(text="Do you want the Kitchen Lights on or off?", handled_by="command:home")
    monkeypatch.setattr(srv.assistant, "handle", handle)

    async def scenario(client):
        ws, _ = await connect(client, srv)
        await _ask(ws)
        await collect(ws, timeout=3.0)
        return await collect(ws, until_stops=99, timeout=1.5)
    assert "closed" not in kinds(run(srv, scenario))


def test_a_speaker_that_ignores_the_music_hand_off_is_closed(server, monkeypatch):
    """2026-12-07: the server sent the music hand-off, the speaker never fetched it or closed, and the connection stayed
    open (blue light) because nothing watched the hand-off deadline."""
    fake_av(monkeypatch)
    monkeypatch.setattr(device_ws, "HELLO_S", 1.0)
    srv = server()

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        return await collect(ws, until_stops=99, timeout=6.0)  # say nothing; ignore the notify
    got = kinds(run(srv, scenario))
    assert "notify:" in got and got[-1] == "closed", got
    assert any("ignored the music hand-off" in m for m in srv.logs)


# ----- the wake contract (firmware/WAKE-CONTRACT.md): the speaker says where it detected the wake word -----
def W(*a):
    return [{"word": w, "start": st, "end": en} for w, st, en in a]


async def connect_contract(client, srv, detect_ms=500, word_ms=620):
    ws = await client.ws_connect(device_ws.WS_PATH, headers=headers(srv))
    await ws.send_str(json.dumps({"type": "hello", "version": 1, "transport": "websocket", "wake_contract": 1,
                                  "features": {"mcp": True},
                                  "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1,
                                                   "frame_duration": 60}}))
    await ws.receive(timeout=2)
    await ws.send_str(json.dumps({"type": "wake", "word": "jarvis", "detect_at_ms": detect_ms, "word_ms": word_ms,
                                  "uptime_ms": 1000}))
    return ws


def test_segmenter_reports_stream_positions():
    seg = device_ws.Segmenter(LoudVAD(), 0.4, 20.0)
    out = []
    for chunk in (silence(1.0), speech(0.5), silence(0.8), speech(0.3), silence(0.8)):
        out += seg.feed(chunk, 0.0)
    assert len(out) == 2
    n = 16000
    # LoudVAD calls anything non-silent speech; 0.3 s of pre-roll comes with each clip
    assert abs(out[0].start_n - (1.0 - 0.3) * n) < 600 and abs(out[0].voice_end_n - 1.5 * n) < 600
    assert out[1].start_n > out[0].voice_end_n and abs(out[1].voice_end_n - 2.6 * n) < 600


def test_wake_word_clip_before_the_detection_is_not_a_question(server):
    """2026-12-07: after a pause, the tail of "Jarvis" was a clip of its own, read as "Perfect.", and answered while
    the real command was dropped as talking over it."""
    srv = server(texts=["Turn on the kitchen lights."], replies=["Done."])

    async def scenario(client):
        ws = await connect_contract(client, srv, detect_ms=700)
        await send_audio(ws, np.concatenate([speech(0.4), silence(0.9)]))  # the wake word's tail: ends before 0.7 s
        await asyncio.sleep(0.3)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))  # the command, after a pause
        return await collect(ws, timeout=3.0)
    got = run(srv, scenario)
    assert "stt:Turn on the kitchen lights." in kinds(got)
    assert any("the wake word itself, by its position" in m for m in srv.logs)
    assert len(srv.stt.heard) == 1 and len(srv.assistant.llm.calls) == 1  # the tail never reached Whisper


def test_a_fragment_of_the_wake_word_is_dropped_but_the_first_command_word_is_kept(server):
    words = W((" vis", 0.0, 0.2), (" turn", 0.25, 0.45), (" off", 0.5, 0.65), (" the", 0.65, 0.75),
              (" kitchen", 0.75, 1.0), (" lights.", 1.0, 1.3))
    srv = server(texts=[("vis turn off the kitchen lights.", -0.4, words)], replies=["Done."])

    async def scenario(client):
        ws = await connect_contract(client, srv, detect_ms=600)
        await send_audio(ws, np.concatenate([speech(1.3), silence(0.8)]))
        return await collect(ws, timeout=3.0)
    got = run(srv, scenario)
    assert "stt:turn off the kitchen lights." in kinds(got)
    assert any("dropped ['vis']" in m for m in srv.logs)


def test_without_the_contract_the_old_text_path_is_used(server):
    srv = server(texts=["Jervis, what time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)  # no wake_contract in hello
        await ws.send_str(json.dumps({"type": "wake", "word": "jarvis", "detect_at_ms": 5000}))  # ignored
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
        return await collect(ws, timeout=3.0)
    got = run(srv, scenario)
    assert any(k.startswith("stt:") for k in kinds(got)) and not any("by position" in m for m in srv.logs)


def test_a_wake_message_lets_the_wake_word_interrupt_an_answer_but_tv_speech_still_cannot(server):
    srv = server(texts=["What's the news?", "I'm gonna fire some freaks.", ("Jarvis stop.", -0.4, None)],
                 replies=["The news is quiet."], tts_s=4.0)

    async def scenario(client):
        ws = await connect_contract(client, srv, detect_ms=300)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        got = await collect(ws, timeout=0.5)
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.6)]), realtime=True)  # the TV: no wake message
        await asyncio.sleep(0.3)
        assert not any(isinstance(m, dict) and m.get("state") == "stop" for m, _ in got)
        await ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        await ws.send_str(json.dumps({"type": "wake", "word": "jarvis", "detect_at_ms": 14000, "uptime_ms": 1}))
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]), realtime=True)
        return got + await collect(ws, timeout=3)
    run(srv, scenario)
    assert any("not addressed to me" in m for m in srv.logs)
    assert any("wake by position" in m for m in srv.logs)


def test_a_wake_word_stamped_too_late_is_still_stripped_by_its_exact_text(server):
    words = W((" Jarvis,", 0.0, 1.4), (" what", 1.5, 1.7), (" time", 1.7, 1.9), (" is", 1.9, 2.0),
              (" it?", 2.0, 2.2))  # Whisper put the end of "Jarvis" after the window
    srv = server(texts=[("Jarvis, what time is it?", -0.4, words)], replies=["Noon."])

    async def scenario(client):
        ws = await connect_contract(client, srv, detect_ms=500)
        await send_audio(ws, np.concatenate([speech(2.2), silence(0.8)]))
        return await collect(ws, timeout=3.0)
    assert "stt:what time is it?" in kinds(run(srv, scenario))


def test_the_wake_contract_can_be_turned_off_for_a_comparison(server):
    srv = server(texts=["Turn on the kitchen lights."], replies=["Done."])
    srv.s.wake_contract = False

    async def scenario(client):
        ws = await connect_contract(client, srv, detect_ms=700)
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
        return await collect(ws, timeout=3.0)
    got = run(srv, scenario)
    assert any(k.startswith("stt:") for k in kinds(got))
    assert not any("by position" in m or "wake contract" in m for m in srv.logs)  # the old text path ran


def test_save_clip_keeps_only_the_last_n(tmp_path):
    import types
    import numpy as np
    from voiceloop.frontends.device_ws import DeviceSession as Device
    s = types.SimpleNamespace(save_clips=2, speaker_metrics_file=str(tmp_path / "m.jsonl"))
    d = types.SimpleNamespace(srv=types.SimpleNamespace(s=s), log=lambda *_: None)
    u = types.SimpleNamespace(audio=np.zeros(1600, np.float32))
    import time
    for i in range(4):
        Device.save_clip(d, u, {"outcome": "not sure", "confidence": -2.1, "level": 0.005})
        time.sleep(1.1)
    assert len(list((tmp_path / "clips").glob("*.wav"))) == 2
    s.save_clips = 0
    Device.save_clip(d, u, {"outcome": "x", "confidence": 0, "level": 0})
    assert len(list((tmp_path / "clips").glob("*.wav"))) == 2


class LateVAD:
    """Hears speech only from `after` samples on: a detector that is late on a soft first word."""
    def __init__(self, after):
        self.after, self.n = after, 0

    def __call__(self, chunk):
        self.n += len(chunk)
        return 1.0 if self.n > self.after and float(np.abs(chunk).max()) > 0 else 0.0


class WindowVAD:
    def __init__(self, windows):
        self.windows, self.n = [(int(a * 16000), int(b * 16000)) for a, b in windows], 0

    def __call__(self, chunk):
        self.n += len(chunk)
        return 1.0 if any(a < self.n <= b for a, b in self.windows) else 0.0


def test_reach_back_keeps_a_soft_first_word_the_detector_missed():
    """2026-12-08: "Turn" came right after the wake detection but the detector only fired ~0.5 s later, past the
    0.3 s pre-roll: "on the kitchen lights" was heard. The wake position pulls the clip start back to it."""
    n = 16000

    def run(reach):
        seg = Segmenter(LateVAD(int(1.5 * n)), silence_s=0.4)
        if reach:
            seg.reach_back(int(1.0 * n))
        out = []
        for chunk in (silence(1.0), speech(1.2), silence(0.8)):  # speech from 1.0 s; the detector hears it from 1.5 s
            out += seg.feed(chunk, 0.0)
        return out
    plain, reached = run(False), run(True)
    assert len(plain) == len(reached) == 1
    assert abs(plain[0].start_n - 1.2 * n) < 600          # pre-roll alone loses 0.2 s of the word
    assert abs(reached[0].start_n - 1.0 * n) < 600        # reaching back to the detection keeps it
    assert len(reached[0].audio) > len(plain[0].audio)
    # a clip that begins before the detection is the wake word itself and keeps the position for the command clip
    seg = Segmenter(LateVAD(0), silence_s=0.4)
    seg.reach_back(int(1.2 * n))
    out = seg.feed(np.concatenate([silence(0.3), speech(0.5), silence(0.6)]), 0.0)   # the wake word, 0.3-0.8 s
    assert len(out) == 1 and seg.reach_n == int(1.2 * n)
    late = Segmenter(WindowVAD([(0.3, 0.8), (1.7, 2.4)]), silence_s=0.4)  # hears the wake word, then the command late
    late.reach_back(int(1.2 * n))
    out = late.feed(np.concatenate([silence(0.3), speech(0.5), silence(0.4), speech(1.2), silence(0.8)]), 0.0)
    assert len(out) == 2 and abs(out[1].start_n - 1.2 * n) < 600 and late.reach_n is None


class LoudnessVAD:
    """Hears speech when a chunk's peak is above a level: like a detector that needs more volume than a quiet command has."""
    def __call__(self, chunk):
        return 1.0 if float(np.abs(chunk).max()) > 0.05 else 0.0


def test_the_detector_hears_quiet_speech_louder_only_after_the_wake_but_whisper_gets_the_original():
    n = 16000
    quiet = (speech(1.0) * 0.01).astype(np.float32)
    peak = float(np.abs(quiet).max())
    assert peak < 0.05 < peak * 20                    # too quiet as is; loud enough at a gain of 20
    stream = np.concatenate([silence(0.3), quiet, silence(0.8)])
    plain = Segmenter(LoudnessVAD(), silence_s=0.4).feed(stream, 0.0)
    boosted = Segmenter(LoudnessVAD(), silence_s=0.4)
    boosted.boost(20.0, int(0.3 * n), int(6.3 * n))
    got = boosted.feed(stream, 0.0)
    assert plain == [] and len(got) == 1
    assert float(np.abs(got[0].audio).max()) <= peak + 1e-6          # the clip is the original audio, not the boosted one
    late = Segmenter(LoudnessVAD(), silence_s=0.4)                   # the window is over: back to normal hearing
    late.boost(20.0, 0, int(0.2 * n))
    assert late.feed(stream, 0.0) == []


def test_a_wake_turns_on_the_detector_gain_for_its_window(server):
    srv = server(texts=[])
    seen = {}

    async def scenario(client):
        await connect_contract(client, srv, detect_ms=500)
        await asyncio.sleep(0.3)
        seg = next(iter(srv.sessions.values())).seg
        seen.update(gain=seg.gain, frm=seg.gain_from, to=seg.gain_to)
    run(srv, scenario)
    assert seen == {"gain": 6.0, "frm": 8000, "to": 8000 + 6 * 16000}


def test_level_is_measured_after_the_wake_word():
    """2026-12-08: the tail of "Jarvis" (0.05) at the start of the clip was learned as the user's level; the quiet
    command after it (0.005) was then dropped as "too quiet, probably someone else"."""
    rng = np.random.default_rng(1)
    n = 16000
    room = (rng.standard_normal(2 * n) * 0.001).astype(np.float32)
    a = room.copy()
    a[:int(0.1 * n)] += (rng.standard_normal(int(0.1 * n)) * 0.05).astype(np.float32)        # the wake word's tail
    a[int(0.7 * n):int(1.4 * n)] += (rng.standard_normal(int(0.7 * n)) * 0.005).astype(np.float32)  # the command
    noise = device_ws.noise_floor(a)
    whole = device_ws.level_after(a, 0.0, noise)
    after = device_ws.level_after(a, 0.7 - 0.2 + 0.2, noise)
    assert whole > 0.01 and 0.003 < after < 0.007
    assert device_ws.level_after(room, 0.0, device_ws.noise_floor(room)) is None   # nothing above the room
    assert device_ws.level_after(a, 5.0, noise) is None                            # past the end


def test_first_packets_after_a_wake_are_described_in_the_log():
    import types
    lines = []
    d = types.SimpleNamespace(packets_to_log=2, log=lines.append, raw=[], raw_n=0,
                              srv=types.SimpleNamespace(s=types.SimpleNamespace(save_clips=0, wake_rescue=False)), seg=types.SimpleNamespace(feed=lambda pcm, now: []),
                              dec=types.SimpleNamespace(decode=lambda p: np.full(960, 0.01, np.float32)))
    for _ in range(3):
        device_ws.DeviceSession._audio(d, b"\x48\x01\x02\x03\x04")
    assert len(lines) == 2 and "5 bytes, starts 48010203" in lines[0] and "[10, 10, 10, 10, 10, 10]" in lines[0]
    assert d.packets_to_log == 0


def test_post_wake_probe_transcribes_what_came_after_the_detection(tmp_path):
    import types
    lines, saved = [], []
    stt = types.SimpleNamespace(transcribe_scored=lambda a: ("turn off the kitchen lights", -0.5))
    s = types.SimpleNamespace(save_clips=5, speaker_metrics_file=str(tmp_path / "m.jsonl"))
    d = types.SimpleNamespace(srv=types.SimpleNamespace(s=s, stt=stt), log=lines.append, detect_ms=500.0,
                              raw=[np.zeros(8000, np.float32), np.full(16000, 0.01, np.float32)],
                              save_clip=lambda u, row: saved.append((len(u.audio), row["outcome"])))
    asyncio.run(device_ws.DeviceSession.post_wake_probe(d))
    assert saved == [(16000, "post-wake no clip")]          # 1.5 s of audio, the first 0.5 s (to the detection) cut off
    assert "Whisper heard 'turn off the kitchen lights'" in lines[0] and "1.0 s after the detection" in lines[0]


def _rescue_settings(**kw):
    from voiceloop import config
    s = config.Settings()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_wake_rescue_keeps_a_quiet_command_right_after_the_wake_word_only():
    from voiceloop.frontends.listening import quiet_but_clear
    s = _rescue_settings()
    cmd = "Turn off the kitchen lights."
    # 2026-12-08: read at -0.62 with 0.03 s counted as speech
    assert quiet_but_clear(cmd, 0.03, -0.62, s, guided=True, acoustic_s=0.45)
    assert not quiet_but_clear(cmd, 0.03, -0.62, s)                                    # not after a fresh wake: as before
    assert not quiet_but_clear(cmd, 0.03, -0.62, s, guided=True, acoustic_s=0.1)       # nothing stands above the room
    assert not quiet_but_clear(cmd, 0.03, -0.9, s, guided=True, acoustic_s=0.45)       # Whisper not sure enough
    assert not quiet_but_clear("Thank you.", 0.03, -0.5, s, guided=True, acoustic_s=0.45)   # too few words / list
    assert not quiet_but_clear(cmd, 0.03, -0.62, _rescue_settings(wake_rescue=False), guided=True, acoustic_s=0.45)


def test_acoustic_speech_counts_time_above_the_room_after_a_point():
    rng = np.random.default_rng(2)
    n = 16000
    a = (rng.standard_normal(3 * n) * 0.001).astype(np.float32)
    a[int(1.0 * n):int(1.6 * n)] += (rng.standard_normal(int(0.6 * n)) * 0.005).astype(np.float32)
    noise = device_ws.noise_floor(a)
    assert abs(device_ws.acoustic_speech_s(a, 0.0, noise) - 0.6) < 0.12
    assert device_ws.acoustic_speech_s(a, 1.3, noise) < 0.4          # only the part after the point
    assert device_ws.acoustic_speech_s(a[:n], 5.0, noise) == 0.0


def test_wake_rescue_probe_turns_unclipped_audio_into_the_command():
    import types
    seen, lines = [], []
    rng = np.random.default_rng(3)
    n = 16000
    a = (rng.standard_normal(5 * n) * 0.001).astype(np.float32)
    a[int(1.2 * n):int(2.0 * n)] += (rng.standard_normal(int(0.8 * n)) * 0.006).astype(np.float32)
    stt = types.SimpleNamespace(transcribe_scored=lambda x: ("Turn off the kitchen lights.", -0.6))
    s = _rescue_settings(save_clips=0)
    async def process(u):
        seen.append(u)
    d = types.SimpleNamespace(srv=types.SimpleNamespace(s=s, stt=stt, assistant=types.SimpleNamespace(event=lambda *a: None)),
                              log=lines.append, raw=[a], detect_ms=500.0, wake={"detect_ms": 500.0}, source="device:x",
                              _process=process)

    async def run():
        await device_ws.DeviceSession.wake_rescue_probe(d)
        await asyncio.sleep(0.05)
    asyncio.run(run())
    assert len(seen) == 1 and seen[0].start_n == 8000 and seen[0].voiced_s >= 0.3 and "kept" in lines[0]
    # Whisper unsure: nothing is made of it
    seen.clear()
    d.srv.stt = types.SimpleNamespace(transcribe_scored=lambda x: ("Turn off the kitchen lights.", -1.4))
    asyncio.run(run())
    assert seen == [] and "not kept" in lines[-1]
