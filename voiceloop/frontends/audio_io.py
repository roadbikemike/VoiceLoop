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


class Speaker:
    """Makes speech for the next sentence in one thread while the current one plays in another."""

    def __init__(self, tts, output):
        self.tts, self.output = tts, output
        self.text_q, self.audio_q = queue.Queue(), queue.Queue()
        self.first_audio = None
        self.cancel = threading.Event()
        threading.Thread(target=self._synth, daemon=True).start()
        threading.Thread(target=self._play, daemon=True).start()

    def _synth(self):
        while True:
            text = self.text_q.get()
            try:
                if not self.cancel.is_set():
                    self.audio_q.put(self.tts.synthesize(text))
            except Exception as e:
                print(f"\n  [voice synthesis failed: {e}]", flush=True)
            finally:
                self.text_q.task_done()

    def _play(self):
        while True:
            audio, sr = self.audio_q.get()
            try:
                if not self.cancel.is_set():
                    if self.first_audio is None:
                        self.first_audio = time.time()
                    self.output.play(audio, sr, cancel=self.cancel)
            except Exception as e:  # never leave the main loop waiting forever
                print(f"\n  [voice playback failed: {e}]", flush=True)
            finally:
                self.audio_q.task_done()

    def say(self, text):
        text = text.strip()
        if text and not self.cancel.is_set():
            self.text_q.put(text)

    def wait(self):
        self.text_q.join()
        self.audio_q.join()

    def busy(self):
        return self.text_q.unfinished_tasks > 0 or self.audio_q.unfinished_tasks > 0

    def stop(self):
        """Cut the voice off now and drop everything still queued."""
        self.cancel.set()
        self.output.clear()  # silence now; the output stream itself stays open


def has_input():
    """True when macOS has a default microphone (a Mac mini has none until a headset or USB mic is connected)."""
    try:
        return sd.query_devices(kind="input")["max_input_channels"] > 0
    except (sd.PortAudioError, ValueError):
        return False


def input_name():
    return sd.query_devices(kind="input")["name"]
