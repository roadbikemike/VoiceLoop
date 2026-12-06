"""Does a Whisper vocabulary hint (initial_prompt) help the speaker's commands? Measured, not guessed.

Pre-registered 2026-12-06, before the first run. Adopt the hint only if ALL hold (never loosened after seeing results):
  G1. Command intent accuracy over all speech clips rises by 5 points or more.
  G2. General-question accuracy drops by no more than 2 points.
  G3. Non-speech clips that would be answered (pass the speech detector and the noise filter): no more than without.
  G4. Non-speech transcripts containing the hint's words (play/music/stop/jarvis): no more than without.

Speech: commands and questions said by 8 macOS voices, each in 3 conditions, all through 16 kHz Opus like the speaker:
  clean (level 0.015), quiet (level 0.007 + room hiss), background (level 0.010 + music/TV at 0.002).
  Half the commands are said in one breath with "Jarvis, ..." (stripped as the server does right after a wake).
Non-speech: silence, hiss, and music alone at three levels, cut the way the server cuts them (Silero speech detector).
Music clips come from data/test_audio/ (git-ignored; recorded from two stations for local testing only).
Run: .venv/bin/python tools/stt_bias_test.py
"""
import os
import re
import subprocess
import sys
import tempfile
import time
import types
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from voiceloop.frontends.listening import VAD, not_for_me, strip_wake  # noqa: E402
from voiceloop.skills.radio import _clean, parse  # noqa: E402
from voiceloop.speech.opus import Decoder, Encoder  # noqa: E402

REPO = "mlx-community/whisper-large-v3-turbo"
HINT = ("Jarvis, play Christmas music. Play 80s rock. Stop the music. Turn it up. Turn it down. "
        "What's playing? Something else.")
VOICES = ["Samantha", "Daniel", "Karen", "Moira", "Tessa", "Rishi", "Fred", "Reed (English (US))"]
COMMANDS = [
    ("play Christmas music", ("play", "christmas")),
    ("play some Christmas music", ("play", "christmas")),
    ("play classic rock", ("play", "classic rock")),
    ("play eighties music", ("play", "80s")),
    ("play jazz", ("play", "jazz")),
    ("stop the music", ("stop", None)),
    ("stop", ("stop", "bare")),
    ("turn it up", ("louder", None)),
    ("turn it down", ("quieter", None)),
    ("make it louder", ("louder", None)),
    ("what's playing", ("what", None)),
    ("something else", ("next", None)),
]
QUESTIONS = [
    ("What's the temperature outside?", r"temperature"),
    ("What time is it?", r"time"),
    ("Set a timer for ten minutes.", r"timer.*(10|ten) minutes"),
    ("Turn on the kitchen lights.", r"kitchen lights?"),
    ("What's the weather tomorrow?", r"weather.*tomorrow"),
    ("How many ounces are in a cup?", r"ounces.*cup"),
    ("Who won the game last night?", r"won.*game"),
    ("Remind me to call mom at five.", r"remind.*mom"),
]
RATE = 16000


def say(text, voice):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "a.wav")
        subprocess.run(["say", "-v", voice, "-o", p, "--file-format=WAVE", "--data-format=LEI16@16000", text], check=True)
        with wave.open(p) as w:
            return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0


def at_level(a, rms):
    voiced = a[np.abs(a) > 0.02 * np.max(np.abs(a))]
    return a * (rms / (np.sqrt(np.mean(voiced ** 2)) + 1e-9))


def opus(a):
    enc, dec = Encoder(RATE, 60), Decoder(RATE)
    return np.concatenate([dec.decode(f) for f in enc.frames(a)])


def hiss(n, rms, rng):
    w = np.cumsum(rng.standard_normal(n)) * 0.02 + rng.standard_normal(n)  # a little low end, like a room
    w -= np.convolve(w, np.ones(400) / 400, "same")
    return (w / np.sqrt(np.mean(w ** 2)) * rms).astype(np.float32)


def music(n, rms, rng, clips):
    m = clips[rng.integers(len(clips))]
    start = rng.integers(0, len(m) - n)
    seg = m[start:start + n]
    return (seg / (np.sqrt(np.mean(seg ** 2)) + 1e-9) * rms).astype(np.float32)


def pad(a):
    return np.concatenate([np.zeros(int(0.3 * RATE), np.float32), a, np.zeros(int(0.5 * RATE), np.float32)])


def conditions(speech, rng, clips):
    s = pad(speech)
    n = len(s)
    return {"clean": opus(at_level(s, 0.015)),
            "quiet": opus(at_level(s, 0.007) + hiss(n, 0.001, rng)),
            "background": opus(at_level(s, 0.010) + music(n, 0.002, rng, clips))}


def voiced_s(audio, vad):
    vad.reset()
    n = sum(vad(audio[i:i + VAD.N]) > 0.5 for i in range(0, len(audio) - VAD.N + 1, VAD.N))
    return n * VAD.N / RATE


def intent_of(text):
    t = strip_wake(text, True)
    got = parse(t)
    if got is None:  # the server's garbled-wake-word fallback (music playing): drop one leading word
        m = re.fullmatch(r"\w+,? (.+)", _clean(t))
        got = parse(m.group(1)) if m else None
        got = got if got and got[0] != "play" else None
    return got


def main():
    import mlx_whisper
    clips = [np.load(os.path.join("data/test_audio", f)) for f in sorted(os.listdir("data/test_audio"))
             if f.startswith("music_")]
    if not clips:
        sys.exit("no music clips in data/test_audio/")
    rng = np.random.default_rng(7)
    vad = VAD()
    settings = types.SimpleNamespace(min_voiced_s=0.3, followup_level=0.5, followup_min_confidence=-1.0)

    def stt(audio, prompt):
        r = mlx_whisper.transcribe(np.asarray(audio, np.float32), path_or_hf_repo=REPO, language="en",
                                   condition_on_previous_text=False, initial_prompt=prompt)
        return r["text"].strip()

    print("Making clips...", flush=True)
    speech = []  # (kind, expected, condition, audio, said)
    for v in VOICES:
        for i, (text, want) in enumerate(COMMANDS):
            said = f"Jarvis, {text}" if (i + VOICES.index(v)) % 2 else text
            for cond, a in conditions(say(said, v), rng, clips).items():
                speech.append(("cmd", want, cond, a, f"{v}: {said}"))
        for text, pattern in QUESTIONS:
            for cond, a in conditions(say(text, v), rng, clips).items():
                speech.append(("q", pattern, cond, a, f"{v}: {text}"))
    quiet = []  # non-speech clips the speech detector would pass on to Whisper
    for k in range(40):
        n = int(rng.uniform(1.0, 3.0) * RATE)
        kind = ["silence", "hiss", "music 0.002", "music 0.005", "music 0.01"][k % 5]
        a = (hiss(n, 0.0002, rng) if kind == "silence" else hiss(n, 0.001, rng) if kind == "hiss"
             else music(n, float(kind.split()[1]), rng, clips))
        a = opus(a)
        vs = voiced_s(a, vad)
        if vs > 0:
            quiet.append((kind, a, vs))
    print(f"{len(speech)} speech clips, {len(quiet)}/40 non-speech clips get past the speech detector", flush=True)

    results = {}
    for label, prompt in (("no hint", None), ("hint", HINT)):
        t = time.time()
        cmd_ok = q_ok = 0
        by_cond, misses = {}, []
        for kind, want, cond, a, said in speech:
            text = stt(a, prompt)
            ok = intent_of(text) == want if kind == "cmd" else bool(re.search(want, text, re.I))
            if kind == "cmd":
                cmd_ok += ok
                c = by_cond.setdefault(cond, [0, 0])
                c[0] += ok
                c[1] += 1
            else:
                q_ok += ok
            if not ok:
                misses.append(f"{said!r} [{cond}] -> {text!r}")
        answered, echoes = [], 0
        for kind, a, vs in quiet:
            text = stt(a, prompt)
            if text and not not_for_me(text, vs, 0.01, -0.5, None, settings):
                answered.append(f"{kind}: {text!r}")
            echoes += bool(re.search(r"\b(play|music|stop|jarvis)\b", text, re.I))
        n_cmd = sum(k == "cmd" for k, *_ in speech)
        n_q = len(speech) - n_cmd
        results[label] = (100 * cmd_ok / n_cmd, 100 * q_ok / n_q, len(answered), echoes)
        print(f"\n== {label} ({time.time() - t:.0f}s) ==")
        print(f"commands {cmd_ok}/{n_cmd} ({100 * cmd_ok / n_cmd:.1f}%): "
              + ", ".join(f"{c} {v[0]}/{v[1]}" for c, v in by_cond.items()))
        print(f"questions {q_ok}/{n_q} ({100 * q_ok / n_q:.1f}%)")
        print(f"non-speech answered: {len(answered)}; with hint words: {echoes}")
        for a in answered[:10]:
            print("   answered", a)
        for m in misses[:25]:
            print("   miss", m)
        if len(misses) > 25:
            print(f"   ... {len(misses) - 25} more misses")

    b, h = results["no hint"], results["hint"]
    g = [h[0] >= b[0] + 5, h[1] >= b[1] - 2, h[2] <= b[2], h[3] <= b[3]]
    print(f"\nG1 commands {b[0]:.1f}% -> {h[0]:.1f}% (need +5): {'PASS' if g[0] else 'FAIL'}")
    print(f"G2 questions {b[1]:.1f}% -> {h[1]:.1f}% (may drop 2): {'PASS' if g[1] else 'FAIL'}")
    print(f"G3 non-speech answered {b[2]} -> {h[2]}: {'PASS' if g[2] else 'FAIL'}")
    print(f"G4 hint words in non-speech {b[3]} -> {h[3]}: {'PASS' if g[3] else 'FAIL'}")
    print(f"\nVERDICT: {'ADOPT the hint' if all(g) else 'do NOT adopt the hint'}")


if __name__ == "__main__":
    main()
