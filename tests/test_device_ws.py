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
from voiceloop.speech.opus import Encoder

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
        return (self.texts.pop(0) if self.texts else ""), -0.2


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


def test_music_streams_between_tts_start_and_stop_and_keeps_the_connection_open(server, monkeypatch):
    """1. play() succeeds on a stream with audio; 2. frames arrive inside tts start...; 3. the connection is NOT
    closed for quiet while it plays (followup_s is 1 s here, we wait 2.5 s); 4. stop() ends it with tts stop."""
    fake_av(monkeypatch)
    srv = server()

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        assert player.playing and player.now == "Test FM"
        got = await collect(ws, timeout=2.5)  # no tts stop expected: the music is still going
        playing_then = player.playing
        closed = any(m == "closed" for m, _ in got)
        player.stop()
        got += await collect(ws, timeout=2.0)
        return got, playing_then, closed
    got, playing_then, closed = run(srv, scenario)
    k = kinds(got)
    assert k[:3] == ["tts:start", "tts:sentence_start", "audio"] or k[:2] == ["tts:start", "tts:Test FM"]
    assert "audio" in k and playing_then and not closed
    assert k[-1] == "tts:stop"
    assert sum(m == "audio" for m, _ in got) > 20  # at least a second of music went out


def test_music_holds_while_an_answer_is_spoken_then_carries_on(server, monkeypatch):
    fake_av(monkeypatch)
    srv = server(texts=["What time is it?"], replies=["Noon."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await asyncio.sleep(0.3)
        await ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.6)]))
        got = await collect(ws, until_stops=3, timeout=8.0)
        player.stop()
        return got
    got = run(srv, scenario)
    k = kinds(got)
    stt = k.index("stt:What time is it?")
    after = k[stt:]
    # the answer is spoken first (its own start...stop), and only then does the music open its stream again
    assert after[:2] == ["stt:What time is it?", "tts:start"]
    assert after.count("tts:start") >= 2, k
    first_stop = after.index("tts:stop")
    assert "audio" not in after[1:2] and any(x == "audio" for x in after[first_stop:]), k


def test_player_is_removed_when_the_speaker_disconnects(server, monkeypatch):
    fake_av(monkeypatch)
    srv = server()

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await ws.close()
        await asyncio.sleep(0.5)
        return player.playing, device_ws.SOURCE_PREFIX + MAC in srv.assistant._players
    playing, registered = run(srv, scenario)
    assert not playing and not registered


def test_music_is_sent_in_whole_opus_frames_so_there_are_no_silent_gaps(server, monkeypatch):
    """Choppy on the real speaker 2026-12-06: each 0.5 s piece ended in a padded frame, a 20 ms hole twice a second."""
    fake_av(monkeypatch)
    srv = server()
    sizes = []
    real = device_ws.DeviceSession._send

    async def spy(self, pcm, stop):
        sizes.append(len(pcm))
        return await real(self, pcm, stop)
    monkeypatch.setattr(device_ws.DeviceSession, "_send", spy)

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await collect(ws, timeout=2.0)
        player.stop()
    run(srv, scenario)
    assert len(sizes) >= 3 and all(n % (24000 * 60 // 1000) == 0 for n in sizes), sizes


def test_what_the_mic_hears_while_music_plays_is_not_a_question(server, monkeypatch):
    """The radio leaks into the mic ("We'll see you next time" was answered, and held the music). Only "Jarvis" listens."""
    fake_av(monkeypatch)
    srv = server(texts=["We'll see you next time."], replies=["Bye."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.8)]))
        got = await collect(ws, timeout=1.5)
        playing = player.playing
        player.stop()
        return got, playing
    got, playing = run(srv, scenario)
    assert not any(isinstance(m, dict) and m.get("type") == "stt" for m, _ in got)
    assert srv.assistant.llm.calls == [] and playing


def test_wake_word_in_the_transcript_is_acted_on_while_music_plays(server, monkeypatch):
    """The speaker did not report "Jarvis" over the music (2026-12-06), so the server listens: "Jervis, what's two plus
    two?" is answered (wake word stripped), the music holds for it and then carries on."""
    fake_av(monkeypatch)
    srv = server(texts=["Jervis, what's two plus two?"], replies=["Four."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await send_audio(ws, np.concatenate([speech(1.0), silence(0.8)]))
        got = await collect(ws, until_stops=2, timeout=8.0)
        playing = player.playing
        player.stop()
        return got, playing
    got, playing = run(srv, scenario)
    k = kinds(got)
    assert "stt:what's two plus two?" in k and playing
    assert srv.assistant.llm.calls[0][0][-1]["content"] == "what's two plus two?"


def test_shutdown_closes_speakers_that_are_playing_music(server, monkeypatch):
    """Found 2026-12-06: kill left the old server streaming, because the open connection kept it alive."""
    fake_av(monkeypatch)
    srv = server()

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await client.server.app.shutdown()
        await asyncio.sleep(0.3)
        return player.playing, ws.closed or (await ws.receive(timeout=1)).type
    playing, closed = run(srv, scenario)
    assert not playing and closed


def test_a_damaged_packet_in_the_stream_is_skipped_not_a_dropped_station(server, monkeypatch):
    """2026-12-06: "Invalid data found when processing input" dropped Christmas FM and reconnected (a gap in the music)."""
    fake_av(monkeypatch, bad_every=7)
    srv = server()

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        drops = []
        player.on_drop = drops.append
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        got = await collect(ws, timeout=2.0)
        playing = player.playing
        player.stop()
        return got, playing, drops
    got, playing, drops = run(srv, scenario)
    assert playing and not drops and sum(m == "audio" for m, _ in got) > 20


def _music_run(server, monkeypatch, said, gain, replies=()):
    """Music playing; `said` is heard (at `gain` x normal loudness, no wake word). Returns (stt messages, frames sent)."""
    fake_av(monkeypatch)
    srv = server(texts=[said], replies=list(replies))

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await send_audio(ws, np.concatenate([speech(0.8) * gain, silence(0.8)]))
        got = await collect(ws, timeout=2.0)
        player.stop()
        return got
    return srv, run(srv, scenario)


def test_a_clear_plain_radio_command_works_without_jarvis_while_music_plays(server, monkeypatch):
    """Levels measured 2026-12-06: the radio leaks into the mic at 0.002-0.003, a voice is 0.011-0.014."""
    srv, got = _music_run(server, monkeypatch, "Turn it up.", 1.0, replies=["Louder."])
    assert any(isinstance(m, dict) and m.get("type") == "stt" and m["text"] == "Turn it up." for m, _ in got)


def test_the_same_words_at_the_radios_leak_level_are_ignored(server, monkeypatch):
    srv, got = _music_run(server, monkeypatch, "Turn it up.", 0.05)
    assert not any(isinstance(m, dict) and m.get("type") == "stt" for m, _ in got) and srv.assistant.llm.calls == []


def test_other_speech_without_jarvis_is_ignored_even_when_loud(server, monkeypatch):
    srv, got = _music_run(server, monkeypatch, "What time is it?", 1.0, replies=["Noon."])
    assert not any(isinstance(m, dict) and m.get("type") == "stt" for m, _ in got) and srv.assistant.llm.calls == []


def test_the_music_keeps_playing_while_the_server_transcribes_what_the_mic_heard(server, monkeypatch):
    """Dropouts at random on the real speaker: the music paused for every utterance the server was transcribing."""
    fake_av(monkeypatch)
    srv = server(texts=["Thank you."])
    held = []

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        session = srv.sessions[MAC.lower()] if MAC.lower() in srv.sessions else next(iter(srv.sessions.values()))
        await session.process_lock.acquire()  # as if transcribing
        held.append(player.held())
        session.process_lock.release()
        player.stop()
    run(srv, scenario)
    assert held == [False]


def test_music_goes_down_not_off_while_it_listens_after_jarvis(server, monkeypatch):
    fake_av(monkeypatch)
    srv = server()
    levels = []
    real = device_ws.DeviceSession._send

    async def spy(self, pcm, stop):
        levels.append(float(np.max(np.abs(pcm))) if len(pcm) else 0.0)
        return await real(self, pcm, stop)
    monkeypatch.setattr(device_ws.DeviceSession, "_send", spy)

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await collect(ws, timeout=0.8)
        before = len(levels)
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await collect(ws, timeout=0.8)
        player.stop()
        return before
    before = run(srv, scenario)
    normal, after = max(levels[:before]), levels[before:]
    assert after and max(after) > 0 and max(after) < 0.5 * normal  # still playing, but quieter


def test_music_comes_back_as_soon_as_the_answer_is_done_not_when_the_listening_window_ends(server, monkeypatch):
    """2026-12-06: "louder" took a few seconds to be heard: the 6 s listening window was never cancelled."""
    fake_av(monkeypatch)
    srv = server(texts=["Turn it up."], replies=["Louder."])

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        await send_audio(ws, np.concatenate([speech(0.8), silence(0.8)]))
        await collect(ws, timeout=4.0)  # until the answer's tts stop
        left = player.hold_until - time.time()
        player.stop()
        return left
    assert run(srv, scenario) <= 0


def test_after_the_speaker_hears_jarvis_over_music_the_server_stays_quiet_so_it_can_listen(server, monkeypatch):
    """With wake-word detection during playback the speaker aborts the music and listens. A new tts start from us
    would put it back into speaking and cut the question off."""
    fake_av(monkeypatch)
    srv = server()

    async def scenario(client):
        ws, _ = await connect(client, srv)
        player = srv.assistant._players[device_ws.SOURCE_PREFIX + MAC]
        await asyncio.to_thread(player.play, "http://radio.example/stream", "Test FM")
        await collect(ws, timeout=0.6)
        await ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        await ws.send_str(json.dumps({"type": "listen", "state": "detect", "text": "Jarvis"}))
        sent = time.time()
        got = await collect(ws, timeout=1.5)  # the question has not come yet
        player.stop()
        return got, sent
    got, sent = run(srv, scenario)
    assert not [m for m, _ in got if isinstance(m, dict) and m.get("state") == "start"]  # no new stream
    assert not [t for m, t in got if m == "audio" and t > sent + 0.5]  # only what was already in flight
