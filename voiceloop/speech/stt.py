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
                                         condition_on_previous_text=False, initial_prompt=self.hint,
                                         temperature=0.0)
        segs = r.get("segments") or []
        n = sum(len(sg.get("tokens") or [1]) for sg in segs)
        conf = sum(sg.get("avg_logprob", 0.0) * len(sg.get("tokens") or [1]) for sg in segs) / n if n else 0.0
        return r["text"].strip(), conf

    def transcribe_words(self, audio):
        """(text, confidence, words): as transcribe_scored, plus [{"word", "start", "end"}] in seconds from the start
        of `audio` (Whisper's word timestamps, good to about 0.1-0.2 s). Slower, so only for the clip that holds the
        speaker's wake-word detection."""
        with self.lock:
            r = self._whisper.transcribe(np.asarray(audio, np.float32), path_or_hf_repo=self.repo, language="en",
                                         condition_on_previous_text=False, initial_prompt=self.hint,
                                         temperature=0.0, word_timestamps=True)
        segs = r.get("segments") or []
        n = sum(len(sg.get("tokens") or [1]) for sg in segs)
        conf = sum(sg.get("avg_logprob", 0.0) * len(sg.get("tokens") or [1]) for sg in segs) / n if n else 0.0
        words = [{"word": w.get("word", ""), "start": float(w.get("start", 0.0)), "end": float(w.get("end", 0.0))}
                 for sg in segs for w in (sg.get("words") or [])]
        return r["text"].strip(), conf, words

    def warm(self):
        with self.lock:
            self._whisper.transcribe(np.zeros(RATE, np.float32), path_or_hf_repo=self.repo)


class Qwen3STT:
    """Alternative engine (setting stt_engine = "qwen3"): Qwen3-ASR on the Mac's GPU, with its forced aligner for word
    times. Same methods as STT. Its "confidence" is the average log-probability of the tokens it chose, like Whisper's,
    but it is almost always near 0, even for wrong reads (2026-12-08, 50 clips): it cannot tell a wrong word from a
    right one, so the confidence gates mostly stand idle with this engine. It rarely produces junk, though."""

    def __init__(self, repo="Qwen/Qwen3-ASR-1.7B", aligner="Qwen/Qwen3-ForcedAligner-0.6B", hint=None):
        import mlx.core as mx
        import mlx_qwen3_asr as q
        from mlx_qwen3_asr import generate as gen
        self._mx, self._q, self.repo, self.aligner, self.hint = mx, q, repo, aligner, hint or ""
        self.lock = threading.Lock()
        self._lp = []
        orig = gen._sample

        def spy(logits, temperature):  # record how sure the decoder was of each token it picked
            tok = orig(logits, temperature)
            lg = logits.reshape(-1).astype(mx.float32)
            self._lp.append(float(lg[tok] - mx.logsumexp(lg)))
            return tok
        gen._sample = spy

    def _run(self, audio, words):
        audio = np.asarray(audio, np.float32)
        if len(audio) < RATE // 10:
            return "", 0.0, []
        with self.lock:
            self._lp = []
            kw = dict(model=self.repo, language="English", context=self.hint)
            if words:
                kw.update(return_timestamps=True, forced_aligner=self.aligner)
            r = self._q.transcribe(audio, **kw)
            lp = list(self._lp)
        conf = sum(lp) / len(lp) if lp else 0.0
        out = []
        for sg in (r.segments or []) if words else []:
            get = sg.get if isinstance(sg, dict) else (lambda k, d=None: getattr(sg, k, d))
            out.append({"word": " " + str(get("text", "")).strip(),  # Whisper's words carry a leading space; callers join them
                        "start": float(get("start", 0.0) or 0.0),
                        "end": float(get("end", 0.0) or 0.0)})
        return r.text.strip(), conf, out

    def transcribe(self, audio):
        return self._run(audio, False)[0]

    def transcribe_scored(self, audio):
        text, conf, _ = self._run(audio, False)
        return text, conf

    def transcribe_words(self, audio):
        return self._run(audio, True)

    def warm(self):
        self._run(np.zeros(RATE, np.float32), True)


def make_stt(s):
    """The speech-to-text engine named by the stt_engine setting (default Whisper)."""
    if getattr(s, "stt_engine", "whisper") == "qwen3":
        return Qwen3STT(s.qwen_asr, s.qwen_aligner, s.whisper_hint)
    return STT(s.whisper, s.whisper_hint)
