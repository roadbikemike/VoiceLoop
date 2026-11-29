"""Text to speech: one sentence -> (float32 mono audio, sample rate). No devices, so the same audio can be
played on the headset or (later) Opus-encoded for a room device.

engine "kokoro" (default, local neural voice, 24 kHz) or "say" (macOS voice, rendered to audio, 22.05 kHz)."""
import os
import re
import subprocess
import tempfile
import threading
import wave

import numpy as np

from .. import HERE

DIGITS = "zero one two three four five six seven eight nine".split()
# North American: +1 555 555 0123, (555) 555-0123, 555.555.0123, 5555550123
US_PHONE = re.compile(r"(?<![\w$.,])(\+)?(?:(1)[\s.-]?)?\(?(\d{3})\)?[\s.-]?(\d{3})[\s.-]?(\d{4})(?!\w)")
INTL_PHONE = re.compile(r"(?<![\w$])\+(\d{1,3})[\s.-]?((?:\d[\s.-]?){5,13}\d)(?!\w)")  # +44 20 7946 0958
LONG_NUMBER = re.compile(r"(?<![\w$.,])\d{7,}(?![\w])")  # codes, account numbers: no commas, 7+ digits


ONES = DIGITS[:1] + "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen " \
    "sixteen seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
# a year: 1100-2099 on its own (not $1961, 1,961, 19.61 or 1961%); "1960s"; "2025-2026" / "2025–26" ranges
YEAR = r"(?:1[1-9]\d\d|20\d\d)"
YEAR_RE = re.compile(rf"(?<![\w$.,])({YEAR})(s?)(?:\s*[-–]\s*({YEAR}|\d\d))?(?![\w%]|[.,]\d)")


def below_100(n):
    return ONES[n] if n < 20 else TENS[n // 10] + (f"-{ONES[n % 10]}" if n % 10 else "")


def year(y, plural=False):
    """1961 -> nineteen sixty-one, 2005 -> two thousand five, 2026 -> twenty twenty-six, 1900 -> nineteen hundred,
    1960s -> nineteen sixties, 2000s -> two thousands."""
    hi, lo = divmod(y, 100)
    if 2000 <= y < 2010:
        words = "two thousand" + (f" {ONES[lo]}" if lo else "")
    elif lo == 0:
        words = f"{below_100(hi)} hundred"
    elif lo < 10:
        words = f"{below_100(hi)} oh {ONES[lo]}"
    else:
        words = f"{below_100(hi)} {below_100(lo)}"
    if not plural:
        return words
    return words[:-1] + "ies" if words.endswith("y") else words + "s"


def _year(m):
    first, plural, second = m.groups()
    said = year(int(first), plural == "s")
    if second:
        end = int(second) if len(second) == 4 else int(first) // 100 * 100 + int(second)
        said += f" to {year(end)}"
    return said


def digits(s):
    return " ".join(DIGITS[int(c)] for c in s)


def _us(m):
    plus, one, *rest = m.groups()
    return ("plus " if plus else "") + ", ".join(digits(g) for g in ([one] if one else []) + rest)


def _intl(m):
    groups = [g for g in re.split(r"[\s.-]", m.group(2)) if g]
    if len(groups) == 1:  # no spacing given: read in threes
        groups = [groups[0][i:i + 3] for i in range(0, len(groups[0]), 3)]
    return "plus " + ", ".join(digits(g) for g in [m.group(1)] + groups)


def spoken(text):
    """Text as it should be said: phone numbers and long digit strings digit by digit, in groups (the voice
    read "+15555550123" as nineteen billion...), and years the way people say them (it read 1961 as "one thousand
    nine hundred sixty-one"). Prices, decimals and numbers with commas are left alone."""
    text = US_PHONE.sub(_us, text)
    text = INTL_PHONE.sub(_intl, text)
    # round numbers ("8000000 people") stay numbers; codes rarely end in 000
    text = LONG_NUMBER.sub(lambda m: m.group() if m.group().endswith("000") else digits(m.group()), text)
    return YEAR_RE.sub(_year, text)


class TTS:
    def __init__(self, engine="kokoro", voice="af_heart", say_voice=""):
        self.engine, self.voice, self.say_voice = engine, voice, say_voice
        self._kokoro = None
        self.lock = threading.Lock()  # one voice at a time (shared by the headset and room devices)

    def _model(self):
        if self._kokoro is None:
            from kokoro_onnx import Kokoro
            self._kokoro = Kokoro(os.path.join(HERE, "models/kokoro/kokoro-v1.0.onnx"),
                                  os.path.join(HERE, "models/kokoro/voices-v1.0.bin"))
        return self._kokoro

    def synthesize(self, text):
        text = spoken(text)
        if self.engine == "say":
            return self._say(text)
        with self.lock:
            audio, sr = self._model().create(text, voice=self.voice, speed=1.0, lang="en-us")
        return np.asarray(audio, np.float32), sr

    def _say(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "say.wav")
            subprocess.run(["say", "-o", path, "--file-format=WAVE", "--data-format=LEI16@22050"]
                           + (["-v", self.say_voice] if self.say_voice else []) + [text], check=True)
            with wave.open(path) as w:
                pcm = np.frombuffer(w.readframes(w.getnframes()), np.int16)
                return (pcm.astype(np.float32) / 32768.0), w.getframerate()

    def warm(self):
        if self.engine != "say":
            self.synthesize("Warm up.")
