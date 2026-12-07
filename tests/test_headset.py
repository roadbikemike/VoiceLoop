"""Headset helpers that don't need a microphone."""
import queue

import numpy as np
import pytest

from voiceloop.frontends.audio_io import get_block
from voiceloop.frontends.headset import is_noise


def test_get_block_skips_only_audio_before_cutoff():
    # A follow-up that starts right after the answer must keep its first word ("What's ..."):
    # only audio heard before the cutoff (the tail of our own voice) is dropped.
    q = queue.Queue()
    for t in (10.0, 10.1, 10.3, 10.4):
        q.put((t, np.full(4, t, np.float32)))
    assert get_block(q, not_before=10.25)[0] == np.float32(10.3)
    assert get_block(q, not_before=10.25)[0] == np.float32(10.4)


def test_noise_filter():
    assert is_noise("Thank you.", 0.5)            # Whisper's favourite phantom
    assert not is_noise("Thank you.", 1.2)        # clearly spoken
    assert is_noise("What's the weather?", 0.1)   # too little speech
    assert not is_noise("What's the weather?", 0.9)
    assert is_noise("Thank you.", 0.9, phrase_min=1.0)  # stricter right after "stop"


def test_looping_transcript_is_noise():
    # Seen 2026-11-28: 0.42 s of sound came back as one phrase repeated 32 times.
    loop = ", ".join(["I have a really good one"] * 32)
    assert is_noise(loop, 0.42)
    assert is_noise(loop, 30.0)                       # a loop is noise however long the sound
    assert is_noise("Set a timer for ten minutes and remind me to call", 0.5)  # too many words for the sound
    assert not is_noise("Set a timer for ten minutes and remind me to call", 2.5)
    assert not is_noise("No, no, I said the other one.", 1.5)


def test_followups_from_someone_else_are_ignored():
    # Seen 2026-11-28: someone talking in another room was answered twice during the follow-up window.
    from voiceloop.config import Settings
    from voiceloop.frontends.headset import not_for_me
    s = Settings()
    me = 0.10
    assert not_for_me("Who won the game?", 1.5, 0.09, -0.3, me, s) == ""            # you, follow-up
    assert "too quiet" in not_for_me("Finally, he's made the hair after", 1.9, 0.02, -0.4, me, s)
    assert "unclear" in not_for_me("Finally, he's made the hair after", 1.9, 0.08, -1.4, me, s)
    assert "not English" in not_for_me("배zust警察", 0.74, 0.09, -0.3, me, s)
    assert not_for_me("Café near the Musée d'Orsay?", 1.5, 0.09, -0.3, me, s) == ""  # accents are fine
    # right after "hey jarvis" there is no level to compare with: only the noise and language checks apply
    assert not_for_me("Who won the game?", 1.5, 0.02, -1.4, None, s) == ""


def test_no_microphone_falls_back_to_spoken_typed_chat(monkeypatch):
    # 2026-11-29: a Mac mini with the headset off has no input device; wake.py crashed with PortAudioError.
    import sounddevice as sd

    from voiceloop.frontends import audio_io, chat, headset

    def no_mic(kind=None):
        raise sd.PortAudioError("Error querying device -1")
    monkeypatch.setattr(sd, "query_devices", no_mic)
    assert audio_io.has_input() is False
    opened = []
    monkeypatch.setattr(chat, "main", lambda speak=None: opened.append(speak))
    monkeypatch.setattr(headset, "Headset", lambda: pytest.fail("tried to open the mic"))
    headset.main()
    assert opened == [headset.config.load().speak]
    monkeypatch.setattr(sd, "query_devices", lambda kind=None: {"name": "Headset", "max_input_channels": 1})
    assert audio_io.has_input() is True


def test_notice_lowers_the_music_and_restores_it(settings, monkeypatch):  # 2026-11-30: timers rang over full music
    from voiceloop.base import Notice
    from voiceloop.core import Assistant
    from voiceloop.db import DB
    from voiceloop.frontends import headset
    from conftest import FakeLLM
    settings.speak = False
    h = headset.Headset(settings, assistant=Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(),
                                                       log=lambda m: None, skills=[]))
    from voiceloop.chime import RATE, chime
    seen = []
    monkeypatch.setattr(h.output, "play", lambda audio, sr, cancel=None: seen.append((h.player.ducked, len(audio), sr)))
    h.deliver(Notice("Your timer is done.", alarm=True))  # the same chime every front end plays, with the music down
    assert seen == [(True, len(chime()), RATE)] and h.player.ducked is False
    h.player.duck(True)  # a conversation has it down: stays down after the notice
    h.deliver(Notice("Reminder.", alarm=True, ring=2))
    assert h.player.ducked is True and len(seen) == 2
    h.deliver(Notice("A watch changed."))  # not an alarm: no sound
    assert len(seen) == 2


def test_a_loud_clear_short_word_is_not_noise():
    # 2026-12-07: "Stop." at 0.29 s was dropped as noise while music played; made-up "Thank you."s are quiet
    from voiceloop import config
    from voiceloop.frontends.listening import not_for_me
    s = config.Settings()
    assert not_for_me("Stop.", 0.29, 0.0137, -0.81, None, s) == ""          # loud and sure: kept
    assert not_for_me("Stop", 0.10, 0.0092, -0.21, None, s) == ""
    assert not_for_me("Stop.", 0.29, 0.0030, -0.81, None, s)                # quiet: still noise
    assert not_for_me("Stop.", 0.29, 0.0137, -2.5, None, s)                 # Whisper unsure: still noise
    assert not_for_me("All right.", 0.03, 0.0432, -0.94, None, s)           # a 0.03 s bang: still noise
    assert not_for_me("Thank you.", 0.29, 0.0137, -0.5, None, s)            # the phantom list still applies
