"""What every voice front end (headset, room devices) uses to decide what to answer: Whisper noise and
hallucination filters, the "someone else is talking" check, wake-word stripping, and the speech detector."""
import re
from difflib import SequenceMatcher

import numpy as np

THINK_RE = re.compile(r"\b(think (about|through|carefully|hard|harder|it through)|take your time|"
                      r"think this through|reason (it|this) out)\b", re.I)
STOP_RE = re.compile(r"\b(stop|cancel|enough|quiet|shut up|halt|pause|okay okay)\b", re.I)  # interrupts an answer
END_RE = re.compile(r"\W*(stop|goodbye|bye|that's all|that is all|thanks,? that's all|never ?mind)\W*")
# Whisper "hears" these in silence or noise (a known quirk); only trusted when there was real speech.
HALLUCINATIONS = {"thank you", "thanks", "thank you very much", "thanks for watching", "thank you for watching",
                  "you", "bye", "okay", "so", "uh", "um", "hmm", "subtitles by the amaraorg community"}


MAX_WORDS_PER_S = 6  # fast talkers reach ~4.5; more words than this per second of speech is Whisper making it up


def repeats(words, n=3, times=3):
    """True if some run of n words appears `times` times in a row (Whisper's looping hallucination)."""
    for i in range(len(words) - n * times + 1):
        chunk = words[i:i + n]
        if all(words[i + k * n:i + (k + 1) * n] == chunk for k in range(1, times)):
            return True
    return False


def is_noise(text, voiced_s, min_voiced_s=0.3, phrase_min=0.8):
    norm = re.sub(r"[^a-z ]", "", text.lower()).strip()
    words = norm.split()
    return (voiced_s < min_voiced_s or (norm in HALLUCINATIONS and voiced_s < phrase_min)
            or len(words) > 4 + MAX_WORDS_PER_S * voiced_s or repeats(words))


FOREIGN_RE = re.compile(r"[^\x00-\u024f\u2000-\u206f\u20ac\u2122]")  # letters outside Latin: not English


def not_for_me(text, voiced_s, level, conf, my_level, s, strict=False):
    """Why this clip should be ignored, or "" to answer it. my_level is set only for follow-ups (no wake word):
    those must be about as loud as the person who woke it, so a voice from another room is not taken as a question."""
    # A short clip that is as loud as real speech and that Whisper is sure of is a short word, not noise. 2026-12-07:
    # "Stop." at 0.29 s (and 0.19, 0.10) was dropped while music played; the made-up "Thank you."s are quiet (mostly
    # 0.001-0.006) or unsure. It still has to clear the other checks (the "Thank you." list, words per second).
    loud_and_sure = (voiced_s >= s.short_min_s and level >= s.short_loud_level
                     and conf >= s.short_min_confidence)
    min_voiced = s.short_min_s if loud_and_sure else s.min_voiced_s
    if not text or is_noise(text, voiced_s, min_voiced, 1.0 if strict else 0.8):
        return f"only {voiced_s:.2f}s of speech; probably noise"
    if FOREIGN_RE.search(text):
        return "not English; probably background noise"
    if my_level is not None:
        if level < s.followup_level * my_level:
            return f"too quiet ({level:.3f} vs your {my_level:.3f}); probably someone else"
        if conf < s.followup_min_confidence:
            return f"unclear (confidence {conf:.2f}); probably background speech"
    return ""


def quiet_but_clear(text, voiced_s, conf, s, guided=False, acoustic_s=0.0):
    """Speech the voice detector undercounts (quiet, from across the room) but Whisper is sure of: kept when the
    clip was addressed to me. 2026-12-07: "Turn off the kitchen lights." at confidence -0.36 had only 0.13 s counted
    as speech and was dropped as noise; of 95 clips dropped that day, it was the only one this would have kept.
    guided (right after the speaker's wake message, wake_rescue): the person has just said "Jarvis", so a little
    less sure is enough and the time above the room after the detection stands in for the detector's count
    (2026-12-08: commands read -0.4 to -0.75 with 0.03-0.1 s counted)."""
    rescue = guided and s.wake_rescue
    if not (s.quiet_rescue or rescue):
        return False
    norm = re.sub(r"[^a-z ]", "", text.lower()).strip()
    words = norm.split()
    need_conf = min(s.quiet_rescue_confidence, s.wake_rescue_confidence) if rescue else s.quiet_rescue_confidence
    counted = voiced_s >= s.short_min_s or (rescue and acoustic_s >= s.wake_rescue_min_s)
    return (conf >= need_conf and len(words) >= s.quiet_rescue_words and counted
            and norm not in HALLUCINATIONS and not repeats(words))


# "Jarvis, what's the weather?" said in one breath: the device sends the wake word audio first.
WAKE_RE = re.compile(r"^\W*(?:(?:hey|hi|ok|okay)\W+)?jarvis\b[\s,.!?;:-]*", re.I)


WAKE_WORD, WAKE_SIMILAR, WAKE_ALONE = "jarvis", 0.75, 0.6
WAKE_NEAR = 0.65  # a whole word this close to "jarvis" is the wake word as Whisper heard it ("Travis" 0.67)


def _letters(words):
    return re.sub(r"[^a-z]", "", " ".join(words).lower())


def strip_wake(text, after_wake=False):
    """The question without the wake word in front of it. Right after the speaker woke (`after_wake`), the first
    words are its own wake-word audio, which Whisper often spells wrong ("Jervis", "Garvis", "he's Jervis"):
    those are dropped when they sound close enough to "jarvis" / "hey jarvis". Never used for follow-ups."""
    out = WAKE_RE.sub("", text, count=1).strip()
    if out != text.strip() or not after_wake:
        return out
    words = text.split()
    if len(words) == 1 and SequenceMatcher(None, _letters(words), WAKE_WORD).ratio() >= WAKE_ALONE:
        return ""  # one word right after waking: the wake word itself
    for n, target in ((2, "hey" + WAKE_WORD), (1, WAKE_WORD)):
        if len(words) >= n and SequenceMatcher(None, _letters(words[:n]), target).ratio() >= WAKE_SIMILAR:
            return " ".join(words[n:]).lstrip(" ,.!?;:-")
    return out


def looks_like_wake(word):
    """One word that is (a piece of) the wake word as Whisper spells it: "Jervis", "Travis", "vis", "arvis"."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return False
    if len(w) >= 3 and w in WAKE_WORD:
        return True  # a piece of it: "vis", "arvis", "jar"
    return SequenceMatcher(None, w, WAKE_WORD).ratio() >= WAKE_NEAR


def strip_wake_by_position(words, detect_s, tol_s=0.2):
    """The command without the wake word, when the speaker said where it detected the wake word. `words`: Whisper's
    [{"word", "start", "end"}] for a clip, `detect_s`: the detection point on the same clock. The wake word is spoken
    before the detection, so only leading words that end by detect_s + tol_s are even considered, and each must look
    like the wake word (or "hey"/"ok" in front of it). A command word spoken just before the detection ("turn") is
    kept, because it does not look like the wake word. Returns (text, dropped words)."""
    i, dropped = 0, []
    while i < len(words) and words[i]["end"] <= detect_s + tol_s:
        w = words[i]["word"]
        if looks_like_wake(w):
            i += 1
        elif (re.sub(r"[^a-z]", "", w.lower()) in ("hey", "hi", "ok", "okay") and i + 1 < len(words)
              and words[i + 1]["end"] <= detect_s + tol_s and looks_like_wake(words[i + 1]["word"])):
            i += 2
        else:
            break
    dropped = [x["word"].strip() for x in words[:i]]
    return "".join(x["word"] for x in words[i:]).strip().lstrip(" ,.!?;:-"), dropped


class VAD:
    """Silero speech detector on 512-sample chunks at 16 kHz. Keeps state between chunks: one per audio stream."""
    N, RATE = 512, 16000

    def __init__(self):
        from silero_vad import load_silero_vad
        self.model = load_silero_vad(onnx=True)

    def reset(self):
        self.model.reset_states()

    def __call__(self, chunk):
        import torch
        return float(self.model(torch.from_numpy(np.ascontiguousarray(chunk, np.float32)), self.RATE))
