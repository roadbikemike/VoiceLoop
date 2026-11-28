"""Mac audio devices for the headset front end (the only code that touches sounddevice)."""
import queue
import sys
import threading
import time

import numpy as np
import sounddevice as sd

RATE, BLOCK = 16000, 1280  # mic: 16 kHz mono, 80 ms blocks (what the wake word model expects)


class MicError(RuntimeError):
    pass


class Output:
    """One output stream, opened once and kept open. Opening a new stream per sentence on a Bluetooth headset
    whose mic is also open made macOS fail intermittently (PortAudio -50 / -9986). Audio is queued into a
    buffer the stream reads from; clear() silences it instantly without closing anything."""

    def __init__(self):
        self.lock = threading.Lock()
        self.buf = np.zeros(0, np.float32)
        self.stream, self.sr = None, None

    def _callback(self, outdata, frames, _time, _status):
        with self.lock:
            n = min(frames, len(self.buf))
            outdata[:n, 0] = self.buf[:n]
            outdata[n:, 0] = 0
            self.buf = self.buf[n:]

    def ensure_open(self):
        if self.stream is not None and self.stream.active:
            return
        for attempt in range(1, 9):  # right after the headset mic opens, macOS is still switching it to call mode
            try:
                self.sr = int(sd.query_devices(kind="output")["default_samplerate"])
                self.stream = sd.OutputStream(samplerate=self.sr, channels=1, dtype="float32",
                                              callback=self._callback)
                self.stream.start()
                return
            except sd.PortAudioError as e:
                print(f"\n  [speaker would not start (attempt {attempt}/8): {e}]", flush=True)
                time.sleep(1.0)
        raise RuntimeError("could not open the audio output")

    def play(self, audio, sr, cancel=None):
        """Queue audio and block until it has played (or `cancel` is set)."""
        self.ensure_open()
        if self.sr != sr:
            n = int(len(audio) * self.sr / sr)
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)
        with self.lock:
            self.buf = np.concatenate([self.buf, audio.astype(np.float32)])
        while True:
            with self.lock:
                left = len(self.buf)
            if left == 0 or (cancel is not None and cancel.is_set()):
                break
            if not self.stream.active:  # device went away mid-sentence
                raise RuntimeError("audio output stopped")
            time.sleep(0.02)
        time.sleep(0.05)  # let the device play out its last block

    def clear(self):
        with self.lock:
            self.buf = np.zeros(0, np.float32)


def get_block(q, not_before=0.0):
    """Next 80 ms of mic audio heard at or after `not_before` (older blocks are skipped).
    If none arrives for 3 s the mic has stopped (e.g. headset disconnected)."""
    while True:
        try:
            heard_at, block = q.get(timeout=3)
        except queue.Empty:
            raise MicError("no audio from the mic for 3 s") from None
        if heard_at >= not_before:
            return block


def drain(q):
    while not q.empty():
        q.get_nowait()


def open_mic(q):
    for attempt in range(1, 6):  # Bluetooth mics sometimes fail to start while switching to call mode
        try:
            stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK,
                                    callback=lambda d, *_: q.put((time.time(), d[:, 0].copy())))
            stream.start()
            return stream
        except sd.PortAudioError as e:
            print(f"  Mic would not start (attempt {attempt}/5): {e}. Retrying...", flush=True)
            time.sleep(1.5)
            reset_devices()
    sys.exit("Mic failed to start 5 times. Reconnect the headset, or try the Mac's built-in/USB mic.")


def reset_devices():
    sd._terminate()  # private sounddevice API: re-scans audio devices
    sd._initialize()


def input_name():
    return sd.query_devices(kind="input")["name"]
