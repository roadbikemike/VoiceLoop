"""The alarm sound, the same on every front end: the Mac headset, typed chat on the Mac speaker, and the room speaker.
Made from tones (no sound files), so each front end can play it through the audio path it already has.

A ringing timer, reminder or alarm sounds this, then says the message on its first ring. Later rings are the sound
alone (you heard the words; the repeat is only there in case you didn't hear the first one)."""
import numpy as np

RATE = 24000      # the voice's sample rate, so no front end has to convert it
SECONDS = 1.6


def _bell(freq, length, rate):
    t = np.arange(int(length * rate)) / rate
    tone = np.sin(2 * np.pi * freq * t) + 0.35 * np.sin(2 * np.pi * freq * 2 * t)
    return tone * np.exp(-5.0 * t) * np.minimum(1.0, t / 0.005)  # a soft strike, then a ring-out


def chime(rate=RATE, volume=0.5):
    """Mono float32 samples: three two-note strikes, about 1.6 s."""
    strike = np.concatenate([_bell(880, 0.2, rate), _bell(1175, 0.35, rate)])
    gap = np.zeros(int(0.1 * rate))
    out = np.concatenate([strike, gap, strike, gap, strike])
    fade = int(0.04 * rate)
    out[-fade:] *= np.linspace(1.0, 0.0, fade)  # no click where the last note is cut off
    out = out / np.max(np.abs(out)) * volume
    return out.astype(np.float32)


def speaks(notice):
    """True if the front end should say the words too: the first ring, or anything that isn't an alarm."""
    return not notice.alarm or notice.ring <= 1


_wav = None


def wav_path():
    """The chime as a .wav file (made once), for the Mac's `afplay` when no audio stream is open."""
    import os
    import tempfile
    import wave
    global _wav
    if _wav and os.path.exists(_wav):
        return _wav
    _wav = os.path.join(tempfile.mkdtemp(prefix="voiceloop-chime-"), "chime.wav")
    with wave.open(_wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes((chime() * 32767).astype(np.int16).tobytes())
    return _wav
