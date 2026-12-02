"""Text to speech: one sentence -> (float32 mono audio, sample rate). No devices, so the same audio can be
played on the headset or (later) Opus-encoded for a room device.

engine "kokoro" (default, local neural voice, 24 kHz) or "say" (macOS voice, rendered to audio, 22.05 kHz)."""
import os
import subprocess
import tempfile
import threading
import wave

import numpy as np

from .. import HERE
from .spoken import spoken

class TTS:
    def __init__(self, engine="kokoro", voice="af_heart", say_voice="", speed=1.0):
        self.engine, self.voice, self.say_voice, self.speed = engine, voice, say_voice, speed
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
            audio, sr = self._model().create(text, voice=self.voice, speed=self.speed,
                                         lang="en-gb" if self.voice.startswith("b") else "en-us")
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
