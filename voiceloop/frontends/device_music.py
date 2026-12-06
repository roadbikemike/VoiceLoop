"""Radio on a room speaker: the same Opus audio path as the voice, kept open while the music plays.

Registered as the speaker's player (`assistant.add_player(source, DeviceMusic(session))`), so the radio skill works
unchanged: play(url, name), stop(), playing, now, volume(delta). The stream is decoded to 24 kHz mono and sent between
"tts start" and "tts stop", like an answer. The music holds (is not sent) while the speaker is being talked to or an
answer is spoken, and carries on afterwards; "Jarvis" over the music reaches the server as the speaker's usual abort.
While it plays, the connection is not closed for being quiet. No firmware change."""
import asyncio
import threading
import time

import numpy as np

from ..skills.radio import PlayError

RATE = 24000
FIRST_AUDIO_S = 8.0   # a station that sends no audio within this is skipped
BUFFER_S = 4.0        # decoded audio kept ahead of sending
READ_TIMEOUT_S = 15.0
RECONNECTS = 1
RECONNECT_WAIT_S = 1.0
CHUNK_S = 0.24        # sent in pieces this long (whole Opus frames), so ducking, holds and "stop" act within about this time
MAX_BAD_PACKETS = 50  # in a row
DUCK = 0.2            # music level while it listens for the question after "Jarvis"
HOLD_S = 6.0          # after "Jarvis", wait this long for the question before the music carries on


def frames(container, av):
    """Decoded audio frames. A damaged packet (live streams have them) is skipped; only a run of bad ones fails."""
    bad = 0
    for packet in container.demux(container.streams.audio[0]):
        if packet.size == 0:
            continue
        try:
            decoded = packet.decode()
            bad = 0
        except av.error.FFmpegError:
            bad += 1
            if bad > MAX_BAD_PACKETS:
                raise
            continue
        yield from decoded


class DeviceMusic:
    def __init__(self, session, loop, level=0.25, log=print):  # quiet: the speaker's own wake word has to hear you over it
        self.session, self.loop, self.level, self.log = session, loop, level, log
        self.now, self.on_drop = None, None
        self.lock = threading.Lock()
        self._job = None  # (stop event, decoder thread, sender task)
        self.hold_until = 0.0   # dimmed (the server heard "Jarvis" in the transcript)
        self.pause_until = 0.0  # silent (the speaker itself heard "Jarvis", stopped playing and is listening)

    @property
    def playing(self):
        job = self._job
        return job is not None and not job[0].is_set() and job[1].is_alive()

    def hold(self, seconds=HOLD_S):
        """The speaker was just woken: keep the music quiet while the question comes."""
        self.hold_until = max(self.hold_until, time.time() + seconds)

    def pause(self, seconds=HOLD_S):
        """The speaker heard "Jarvis" and left its speaking state to listen: do not open the stream again (that would
        pull it back out of listening and cut the question off) until the question is answered or this runs out."""
        self.pause_until = max(self.pause_until, time.time() + seconds)

    def release(self):
        """The question has been answered: the music comes back at once, at its (new) level, not when the window ends."""
        self.hold_until = self.pause_until = 0.0

    def listening(self):
        """Someone just said "Jarvis": the music goes down (not off) while the question is asked."""
        s = self.session
        if s.seg.in_speech and time.time() < self.hold_until:
            self.hold_until = time.time() + 1.5  # the question is still being asked
        if s.seg.in_speech and time.time() < self.pause_until:
            self.pause_until = time.time() + 1.5
        return time.time() < self.hold_until

    def held(self):
        """An answer is being made or spoken: the voice has the speaker, the music waits (it is not mixed in)."""
        return self.session.answering() or time.time() < self.pause_until

    def addressed(self):
        return self.held() or self.listening()

    # ----- control (called from the assistant's worker thread) -----
    def play(self, url, name):
        import av
        stop, ready, failed = threading.Event(), threading.Event(), []
        astop = asyncio.Event()  # the same stop, for the event loop (stop() sets both)
        chunks, lock = [], threading.Lock()
        size = {"n": 0}

        def decode():
            drops = 0
            while not stop.is_set():
                container, got, why = None, False, "the stream ended"
                try:
                    container = av.open(url, timeout=(FIRST_AUDIO_S, READ_TIMEOUT_S))
                    resampler = av.AudioResampler(format="flt", layout="mono", rate=RATE)
                    for frame in frames(container, av):
                        for f in resampler.resample(frame):
                            chunk = np.asarray(f.to_ndarray(), np.float32).reshape(-1)
                            while not stop.is_set():
                                with lock:
                                    if size["n"] < BUFFER_S * RATE:
                                        chunks.append(chunk)
                                        size["n"] += len(chunk)
                                        break
                                time.sleep(0.05)
                        if stop.is_set():
                            return
                        got = True
                        if size["n"] >= RATE // 2:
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
                if not ready.is_set():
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

        def take(n):
            with lock:
                if not chunks:
                    return np.zeros(0, np.float32)
                audio = np.concatenate(chunks)
                out, rest = audio[:n], audio[n:]
                chunks.clear()
                if len(rest):
                    chunks.append(rest)
                size["n"] = len(rest)
                return out

        thread = threading.Thread(target=decode, daemon=True)
        thread.start()
        ready.wait(FIRST_AUDIO_S + 2)
        if failed or not size["n"]:
            stop.set()
            raise PlayError(failed[0] if failed else "no audio")
        self.stop()  # the new station has audio: only now cut the old one
        task = asyncio.run_coroutine_threadsafe(self._send(take, stop, astop, name), self.loop)
        with self.lock:
            self._job, self.now = (stop, thread, task, astop), name

    def stop(self):
        with self.lock:
            job, self._job, self.now = self._job, None, None
        if job:
            job[0].set()
            self.loop.call_soon_threadsafe(job[3].set)

    def volume(self, delta):
        self.level = min(1.0, max(0.05, self.level + delta))
        return self.level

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

    # ----- sending (runs on the server's event loop) -----
    async def _send(self, take, stop, astop, name):
        s, opened, carry = self.session, None, np.zeros(0, np.float32)
        frame = s.enc.frame  # samples in one Opus frame: send only whole frames, or each piece ends in a silent gap  # opened: the session's voice counter when our "tts start" went out
        try:
            while not stop.is_set() and not s.ws.closed:
                if self.held():
                    await asyncio.sleep(0.1)
                    continue
                if opened != s.voice_epoch:
                    await s.send_json({"type": "tts", "state": "start"})
                    await s.send_json({"type": "tts", "state": "sentence_start", "text": name})
                    opened = s.voice_epoch
                pcm = np.concatenate([carry, take(int(CHUNK_S * RATE))])
                whole = len(pcm) // frame * frame
                if not whole:
                    carry = pcm
                    await asyncio.sleep(0.05)
                    continue
                carry = pcm[whole:]
                _, finished = await s._send(pcm[:whole] * self.level * (DUCK if self.listening() else 1.0), astop)
                if not finished and not stop.is_set():
                    opened = None  # open again when the music carries on
        finally:
            if not s.ws.closed and opened == s.voice_epoch and self._job is None:
                await s.send_json({"type": "tts", "state": "stop"})
