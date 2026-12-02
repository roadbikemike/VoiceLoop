"""The alarm sound is the same everywhere, and only the first ring says the words (2026-12-01)."""
import numpy as np
import pytest

from voiceloop.base import Notice
from voiceloop.chime import RATE, chime, speaks, wav_path
from voiceloop.skills._ringer import Ringer


def test_chime_is_a_clean_audible_second_and_a_half():
    c = chime()
    assert c.dtype == np.float32 and c.ndim == 1 and np.isfinite(c).all()
    assert 1.2 < len(c) / RATE < 2.2 and 0.3 < np.max(np.abs(c)) <= 0.5 + 1e-6
    assert np.sqrt(np.mean(c ** 2)) > 0.02  # not near-silent
    assert abs(c[0]) < 0.01 and abs(c[-1]) < 0.01  # no click at either end


def test_chime_at_another_rate_is_the_same_length_in_seconds():
    assert len(chime(16000)) == pytest.approx(len(chime(24000)) * 16000 / 24000, abs=4)


def test_chime_file_plays_the_same_sound(tmp_path):
    import wave
    with wave.open(wav_path()) as f:
        assert f.getframerate() == RATE and f.getnchannels() == 1 and f.getnframes() == len(chime())
    assert wav_path() == wav_path()  # made once


@pytest.mark.parametrize("notice, says", [
    (Notice("a", alarm=True), True), (Notice("a", alarm=True, ring=1), True),
    (Notice("a", alarm=True, ring=2), False), (Notice("a", alarm=True, ring=3), False),
    (Notice("a", ring=3), True), (Notice("a"), True)])
def test_only_the_first_ring_says_the_words(notice, says):
    assert speaks(notice) is says


def test_the_ringer_numbers_its_rings(ctx):
    r = Ringer(ctx)
    r.add("t", lambda n, late: "Your timer is done.", "chat", rings=3, repeat_s=30, kind="timer")
    for _ in range(3):
        r.tick()
        ctx.clock.t += 30
    assert [(n.text, n.ring, n.alarm) for n in ctx.notices] == [("Your timer is done.", i, True) for i in (1, 2, 3)]
    r.tick()
    assert len(ctx.notices) == 3  # three rings, then it stops
