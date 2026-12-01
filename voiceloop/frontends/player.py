"""Plays an internet radio stream on a Mac output device (front ends only; skills reach it through ctx.player).

PyAV decodes the stream (MP3, AAC, HLS...) in a thread into a short buffer; a sounddevice stream plays it.
play() returns only once audio has arrived, so a dead station raises PlayError and the old station keeps playing.
duck() lowers the music while the user talks to the assistant.

Default output: the Mac's built-in speakers (music on a Bluetooth headset with its mic open is phone-call quality),
else the system output. Set MUSIC_OUTPUT to part of another device's name to choose it.
"""
import threading
import time

import numpy as np

from ..skills.radio import PlayError

FIRST_AUDIO_S = 8.0   # a station that sends no audio within this is skipped
BUFFER_S = 4.0        # decoded audio kept ahead of playback
DUCK = 0.15           # music level while the user and assistant talk
READ_TIMEOUT_S = 15.0 # no data this long: the stream has dropped
RECONNECTS = 1        # a dropped stream is reopened this many times in a row before giving up on the station
RECONNECT_WAIT_S = 1.0


class RadioPlayer:
    def __init__(self, device_hint="", level=0.8, log=print):  # 0.5 was too quiet (founder, 2026-11-30)
        self.hint, self.level, self.log = device_hint, level, log
        self.ducked = False
        self.lock = threading.Lock()
        self.now, self._job = None, None  # job: (stop event, thread, output stream)
        self.on_drop = None  # function(name): a station gave out for good (set by the radio skill)

    # ----- device -----
    def _device(self):
        import sounddevice as sd
        outs = [(i, d) for i, d in enumerate(sd.query_devices()) if d["max_output_channels"] > 0]
        want = self.hint.lower()
        for i, d in outs:
            if (want and want in d["name"].lower()) or (not want and "speakers" in d["name"].lower()):
                return i, int(d["default_samplerate"])
        d = sd.query_devices(kind="output")
        return None, int(d["default_samplerate"])

    # ----- control -----
    @property
    def playing(self):
        job = self._job
        return job is not None and job[1].is_alive()

    def play(self, url, name):
        import av
        import sounddevice as sd
        device, rate = self._device()
        stop, ready, failed = threading.Event(), threading.Event(), []
        buf = {"a": np.zeros((0, 2), np.float32)}
        lock = threading.Lock()

        def decode():
            """Fill the buffer from the stream. A stream that drops mid-play is reopened; if that brings no audio,
            on_drop(name) is called (the radio skill moves to the next station) or the music stops."""
            drops = 0
            while not stop.is_set():
                container, got, why = None, False, "the stream ended"
                try:
                    container = av.open(url, timeout=(FIRST_AUDIO_S, READ_TIMEOUT_S))
                    resampler = av.AudioResampler(format="flt", layout="stereo", rate=rate)
                    for frame in container.decode(audio=0):
                        for f in resampler.resample(frame):
                            chunk = f.to_ndarray().reshape(-1, 2)
                            while not stop.is_set():
                                with lock:
                                    if len(buf["a"]) < BUFFER_S * rate:
                                        buf["a"] = np.concatenate([buf["a"], chunk])
                                        break
                                time.sleep(0.05)
                        if stop.is_set():
                            return
                        got = True
                        if len(buf["a"]) >= rate // 2:
                            ready.set()
                except Exception as e:
                    why = str(e)[:80] or type(e).__name__
                finally:
                    if container is not None:
                        try:
                            container.close()
                        except Exception:
                            pass
                if stop.is_set():
                    return
                if not ready.is_set():  # never started: play() reports it and tries the next station
                    failed.append(why)
                    ready.set()
                    return
                drops = 1 if got else drops + 1
                if drops > RECONNECTS:
                    self.log(f"[radio: {name} dropped ({why}); giving up on it]")
                    threading.Thread(target=self._dropped, args=(stop, name), daemon=True).start()
                    return
                self.log(f"[radio: {name} dropped ({why}); reconnecting]")
                time.sleep(RECONNECT_WAIT_S)

        def callback(out, frames, _time, _status):
            gain = self.level * (DUCK if self.ducked else 1.0)
            with lock:
                n = min(frames, len(buf["a"]))
                out[:n] = buf["a"][:n] * gain
                out[n:] = 0
                buf["a"] = buf["a"][n:]

        thread = threading.Thread(target=decode, daemon=True)
        thread.start()
        ready.wait(FIRST_AUDIO_S + 2)
        if failed or not len(buf["a"]):
            stop.set()
            raise PlayError(failed[0] if failed else "no audio")
        stream = sd.OutputStream(device=device, samplerate=rate, channels=2, dtype="float32", callback=callback)
        self.stop()  # the new station has audio: only now cut the old one
        stream.start()
        with self.lock:
            self._job, self.now = (stop, thread, stream), name

    def _dropped(self, stop_event, name):
        with self.lock:
            current = self._job is not None and self._job[0] is stop_event
        if not current:
            return
        if self.on_drop:
            try:
                self.on_drop(name)
                return
            except Exception as e:
                self.log(f"[radio: finding another station failed: {e}]")
        self.stop()

    def stop(self):
        with self.lock:
            job, self._job, self.now = self._job, None, None
        if job:
            stop, _, stream = job
            stop.set()
            try:
                stream.stop()
                stream.close()
            except Exception as e:
                self.log(f"[radio: closing the stream: {e}]")

    def volume(self, delta):
        self.level = min(1.0, max(0.05, self.level + delta))
        return self.level

    def duck(self, on):
        self.ducked = on
