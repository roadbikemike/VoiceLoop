"""Wake-word diagnostic: records 15 s, prints mic level and best "hey jarvis" score each second, saves diag.wav.

Run: .venv/bin/python tools/diag_wakeword.py      (say "hey jarvis" 3-4 times, a few seconds apart)
"""
import os
import queue
import wave

import numpy as np
import sounddevice as sd
from livekit.wakeword import WakeWordModel

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project folder
RATE, BLOCK, SECS = 16000, 1280, int(os.environ.get("DIAG_SECS", "15"))

dev = sd.query_devices(kind="input")
print(f"Mic: {dev['name']} (device default rate {dev['default_samplerate']:.0f} Hz)")
wake = WakeWordModel(models=[os.path.join(HERE, "models/wakeword/hey_jarvis.onnx")])
q = queue.Queue()
audio = []
print(f'Recording {SECS} s. Say "hey jarvis" 3-4 times, a few seconds apart.\n')
print(" sec   mic peak   mic avg   best wake score")
with sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK,
                    callback=lambda d, *_: q.put(d[:, 0].copy())):
    for sec in range(SECS):
        blocks = [q.get() for _ in range(RATE // BLOCK + (1 if sec % 4 == 3 else 0))]  # ~12.5 blocks/s
        x = np.concatenate(blocks)
        audio.append(x)
        best = max(wake.predict(b)["hey_jarvis"] for b in blocks)
        bar = "#" * int(best * 20)
        print(f" {sec+1:3d}   {np.abs(x).max():8.3f}  {np.sqrt((x**2).mean()):8.4f}   {best:6.3f} {bar}", flush=True)

clip = np.concatenate(audio)
with wave.open(os.path.join(HERE, "diag.wav"), "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
    w.writeframes((np.clip(clip, -1, 1) * 32767).astype(np.int16).tobytes())
print(f"\nSaved diag.wav ({len(clip)/RATE:.1f} s). Peak of whole clip: {np.abs(clip).max():.3f}")
print("A peak under ~0.02 means the mic is near silent (permission or wrong device).")
