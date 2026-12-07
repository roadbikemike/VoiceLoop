"""Speech to text: Whisper (MLX, on the Mac's GPU) on a 16 kHz mono float32 array. No devices."""
import threading

import numpy as np

RATE = 16000


class STT:
    def __init__(self, repo="mlx-community/whisper-large-v3-turbo", hint=None):
        import mlx_whisper  # imported here so text-only front ends don't load it
        self._whisper, self.repo, self.hint = mlx_whisper, repo, hint or None
        self.lock = threading.Lock()  # one transcription at a time (headset and room devices can share it)

    def transcribe(self, audio):
        return self.transcribe_scored(audio)[0]

    def transcribe_scored(self, audio):
        """(text, confidence): confidence is Whisper's average log-probability per token (0 = certain; below
        about -1 it is usually guessing, e.g. at distant or overlapping speech)."""
        with self.lock:
            r = self._whisper.transcribe(np.asarray(audio, np.float32), path_or_hf_repo=self.repo, language="en",
                                         condition_on_previous_text=False, initial_prompt=self.hint)
        segs = r.get("segments") or []
        n = sum(len(sg.get("tokens") or [1]) for sg in segs)
        conf = sum(sg.get("avg_logprob", 0.0) * len(sg.get("tokens") or [1]) for sg in segs) / n if n else 0.0
        return r["text"].strip(), conf

    def warm(self):
        with self.lock:
            self._whisper.transcribe(np.zeros(RATE, np.float32), path_or_hf_repo=self.repo)
