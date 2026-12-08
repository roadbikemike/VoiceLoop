"""Speech-to-text engine choice and the alternative Qwen3 engine, without loading any model."""
import types as _types

import numpy as np
import pytest


def _fake_qwen():
    pytest.importorskip("mlx_qwen3_asr")
    from voiceloop.speech.stt import Qwen3STT
    eng = Qwen3STT("repo", "aligner", "hint words")
    calls = []

    def transcribe(audio, **kw):
        calls.append(kw)
        eng._lp.extend([-0.2, -0.4])  # what the spy on the decoder would have recorded
        segs = [{"text": "Jarvis", "start": 0.0, "end": 0.3}, {"text": "lights", "start": 0.9, "end": 1.2}]
        return _types.SimpleNamespace(text=" Jarvis lights ", segments=segs)
    eng._q = _types.SimpleNamespace(transcribe=transcribe)
    return eng, calls


def test_qwen3_engine_reports_text_confidence_and_word_times():
    eng, calls = _fake_qwen()
    text, conf, words = eng.transcribe_words(np.zeros(16000, np.float32))
    assert text == "Jarvis lights" and abs(conf - (-0.3)) < 1e-9
    assert words == [{"word": " Jarvis", "start": 0.0, "end": 0.3}, {"word": " lights", "start": 0.9, "end": 1.2}]
    from voiceloop.frontends.listening import strip_wake_by_position
    assert strip_wake_by_position(words, 0.5) == ("lights", ["Jarvis"])  # joined with spaces, wake word dropped by position
    assert calls[0]["forced_aligner"] == "aligner" and calls[0]["context"] == "hint words" and calls[0]["model"] == "repo"
    text, conf = eng.transcribe_scored(np.zeros(16000, np.float32))
    assert text == "Jarvis lights" and "forced_aligner" not in calls[1]  # word times only when asked for


def test_qwen3_engine_skips_clips_too_short_to_hold_speech():
    eng, calls = _fake_qwen()
    assert eng.transcribe_words(np.zeros(100, np.float32)) == ("", 0.0, []) and calls == []


def test_the_engine_setting_picks_the_recognizer(monkeypatch):
    from voiceloop.speech import stt as stt_mod
    monkeypatch.setattr(stt_mod, "STT", lambda repo, hint: ("whisper", repo, hint))
    assert stt_mod.make_stt(_types.SimpleNamespace(stt_engine="whisper", whisper="m", whisper_hint="h")) == ("whisper", "m", "h")
    pytest.importorskip("mlx_qwen3_asr")
    eng = stt_mod.make_stt(_types.SimpleNamespace(stt_engine="qwen3", qwen_asr="a", qwen_aligner="b", qwen_context="Jarvis", whisper_hint="not for qwen"))
    assert isinstance(eng, stt_mod.Qwen3STT) and eng.repo == "a"
    assert eng.hint == "Jarvis"      # its own hint setting, not Whisper's
