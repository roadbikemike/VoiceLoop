"""Keep-warm: the room-speaker server refreshes Whisper, the voice and the model while idle (2026-12-07: after a
quiet night the first command took 8 s to transcribe and the first answer 20 s)."""
import os
import threading
import time

from conftest import FakeLLM

from voiceloop.core import Assistant
from voiceloop.db import DB
from voiceloop.frontends.device_ws import keep_warm, warm_once


class Step:
    def __init__(self, seconds=0.0, fail=False):
        self.seconds, self.fail, self.calls = seconds, fail, 0

    def warm(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")
        time.sleep(self.seconds)


class Srv:
    def __init__(self, sessions=None):
        self.sessions = sessions or {}


def test_warms_all_three_quietly_when_fast():
    stt, tts, model, logs = Step(), Step(), Step(), []
    took = warm_once(Srv(), model, stt, tts, logs.append)
    assert set(took) == {"whisper", "voice", "model"}
    assert (stt.calls, tts.calls, model.calls) == (1, 1, 1)
    assert logs == []


def test_logs_when_a_step_had_been_swapped_out(monkeypatch):
    monkeypatch.setattr("voiceloop.frontends.device_ws.SLOW_WARM_S", 0.01)
    logs = []
    warm_once(Srv(), Step(), Step(), Step(0.05), logs.append)  # model, whisper, voice
    assert len(logs) == 1 and "voice 0.1s" in logs[0] and "swapped out" in logs[0]


def test_skipped_while_a_speaker_is_talking():
    stt, tts, model = Step(), Step(), Step()
    assert warm_once(Srv({"aa": object()}), model, stt, tts, print) is None
    assert stt.calls == tts.calls == model.calls == 0


def test_a_failure_is_logged_and_the_rest_skipped():
    tts, model, logs = Step(fail=True), Step(), []
    assert warm_once(Srv(), model, Step(), tts, logs.append) is None
    assert model.calls == 0 and "voice failed: boom" in logs[0]


def test_loop_runs_every_interval_until_stopped():
    stt, stop = Step(), threading.Event()
    t = threading.Thread(target=keep_warm, args=(Srv(), Step(), stt, Step(), 0.02 / 60, print, stop), daemon=True)
    t.start()
    time.sleep(0.15)
    stop.set()
    t.join(1)
    assert not t.is_alive() and stt.calls >= 3


def test_model_warm_sends_the_real_prompt_and_tools(settings):
    llm = FakeLLM()
    a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None)
    a.warm()
    system, tools = llm.warmed[-1]
    assert system.startswith(a.system_prompt()[:200])
    assert sorted(t["function"]["name"] for t in tools) == sorted(a.tools())


def test_model_warm_also_readies_the_router_opening(settings):
    from voiceloop.skills import _route
    llm = FakeLLM()
    Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None).warm()
    real = _route.PROMPT.format(context="(none)", text="hi", music="No music is playing now.")
    assert llm.prefixes and real.startswith(llm.prefixes[-1]) and len(llm.prefixes[-1]) > 1000


def test_paused_while_the_model_bench_runs(tmp_path, monkeypatch):
    lock = tmp_path / "bench.lock"
    monkeypatch.setattr("voiceloop.frontends.device_ws.BENCH_LOCK", str(lock))
    stt = Step()
    lock.write_text("1")
    assert warm_once(Srv(), Step(), stt, Step(), print) is None and stt.calls == 0
    old = time.time() - 7 * 3600  # a crashed bench's lock is ignored
    os.utime(lock, (old, old))
    assert warm_once(Srv(), Step(), stt, Step(), print) is not None and stt.calls == 1


def test_the_speaker_server_starts_the_telegram_listener(monkeypatch):
    """2026-12-07: under the launchd service the speaker server was the only process and nothing started Telegram,
    so messages to the bot went unanswered. main() must start it, once, with the assistant it serves."""
    import sys
    import types
    from voiceloop import config
    from voiceloop.frontends import device_ws, telegram_bridge

    class Thing:
        def __init__(self, *a, **k):
            self.settings = config.Settings(keep_warm_min=0)

        def __getattr__(self, name):
            return lambda *a, **k: None
    started = []
    monkeypatch.setattr(config, "load", lambda: config.Settings(keep_warm_min=0, device_ids=["x"]))
    monkeypatch.setattr(device_ws, "Assistant", Thing)
    monkeypatch.setattr(device_ws, "DeviceServer", Thing)
    monkeypatch.setattr(device_ws.web, "run_app", lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "voiceloop.speech.stt", types.SimpleNamespace(STT=Thing, make_stt=lambda s: Thing()))
    monkeypatch.setitem(sys.modules, "voiceloop.speech.tts", types.SimpleNamespace(TTS=Thing))
    monkeypatch.setattr(telegram_bridge, "start", lambda assistant, log=print: started.append(assistant))
    monkeypatch.setattr(sys, "argv", ["device_ws"])
    device_ws.main()
    assert len(started) == 1 and isinstance(started[0], Thing)
