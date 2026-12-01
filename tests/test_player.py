"""Radio player: dropped streams are reopened once, then handed to on_drop. Fake PyAV and sounddevice: no network,
no audio. Written 2026-11-30 before running against the new reconnect code."""
import sys
import threading
import time
import types

import numpy as np
import pytest

from voiceloop.frontends import player as player_mod
from voiceloop.skills.radio import PlayError

RATE = 48000


class Frame:
    def to_ndarray(self):
        return np.zeros((1, 2 * 4800), np.float32)  # 0.1 s of stereo


class Container:
    def __init__(self, script):
        self.script = script  # list of frame counts, then "drop" / "end"

    def decode(self, audio=0):
        for step in self.script:
            if step == "drop":
                raise OSError("connection reset")
            if step == "end":
                return
            for _ in range(step):
                yield Frame()

    def close(self):
        pass


class FakeAV(types.ModuleType):
    def __init__(self, connections):
        super().__init__("av")
        self.connections, self.opened = list(connections), 0

    def open(self, url, timeout=None):
        self.opened += 1
        if not self.connections:
            raise OSError("no route to host")
        c = self.connections.pop(0)
        if c == "refuse":
            raise OSError("connection refused")
        return Container(c)

    class AudioResampler:
        def __init__(self, **kw):
            pass

        def resample(self, frame):
            return [frame]


class FakeStream:
    def __init__(self, **kw):
        self.callback = kw["callback"]

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass


@pytest.fixture
def make(monkeypatch):
    def _make(connections):
        av = FakeAV(connections)
        sd = types.ModuleType("sounddevice")
        sd.OutputStream = FakeStream
        monkeypatch.setitem(sys.modules, "av", av)
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        monkeypatch.setattr(player_mod, "RECONNECT_WAIT_S", 0.01)
        monkeypatch.setattr(player_mod, "BUFFER_S", 100.0)  # never wait for playback in these tests
        logs = []
        p = player_mod.RadioPlayer(log=logs.append)
        p._device = lambda: (None, RATE)
        drops = []
        p.on_drop = drops.append
        return p, av, drops, logs
    return _make


def wait(cond, s=2.0):
    end = time.time() + s
    while time.time() < end and not cond():
        time.sleep(0.01)
    return cond()


def test_dead_station_raises(make):
    p, av, drops, _ = make(["refuse"])
    with pytest.raises(PlayError):
        p.play("http://x/dead", "Dead FM")
    assert drops == [] and not p.playing


def test_drop_then_reconnect_keeps_playing(make):
    p, av, drops, logs = make([[10, "drop"], [10_000]])
    p.play("http://x/a", "A FM")
    assert wait(lambda: av.opened == 2)
    assert drops == [] and any("reconnecting" in m for m in logs)


def test_drop_and_failed_reconnect_hands_over(make):
    p, av, drops, logs = make([[10, "drop"], "refuse"])
    p.play("http://x/a", "A FM")
    assert wait(lambda: drops == ["A FM"])
    assert any("giving up" in m for m in logs)


def test_stream_that_ends_is_a_drop_too(make):
    p, av, drops, _ = make([[10, "end"], [0, "end"]])
    p.play("http://x/a", "A FM")
    assert wait(lambda: drops == ["A FM"])


def test_each_good_reconnect_resets_the_count(make):
    p, av, drops, _ = make([[10, "drop"], [10, "drop"], [10, "drop"], [10_000]])
    p.play("http://x/a", "A FM")
    assert wait(lambda: av.opened == 4)
    assert drops == []


def test_stopped_on_purpose_is_not_a_drop(make):
    p, av, drops, _ = make([[10_000_000]])
    p.play("http://x/a", "A FM")
    p.stop()
    time.sleep(0.1)
    assert drops == [] and av.opened == 1


def test_no_handler_stops(make):
    p, av, drops, _ = make([[10, "drop"], "refuse"])
    p.on_drop = None
    p.play("http://x/a", "A FM")
    assert wait(lambda: p.now is None)
