"""Radio on a room speaker through the firmware's own `notify` player.

The speaker plays an Ogg Opus stream from an http URL while it is idle (voice processing off, "Jarvis" still heard).
So the music is not sent over the conversation connection: after the answer that started or changed it, the server
sends {"type": "notify", "audio_url": ".../xiaozhi/radio/<id>.ogg"}; the patched firmware (voiceloop-notify-in-
conversation.patch) closes the conversation and plays that stream. This server decodes the station, applies the volume
and serves it as a chunked Ogg Opus response. "Jarvis" makes the firmware stop the stream and open a conversation;
after the answer the music resumes (at a new volume or station if asked); "stop" does not resume.

Registered as the speaker's player (`assistant.add_player(source, DeviceMusic(...))`), so the radio skill works
unchanged: play(url, name), stop(), playing, now, volume(delta). One DeviceMusic per speaker, kept across connections."""
import asyncio
import json
import os
import queue
import secrets
import struct
import threading
import time

import numpy as np

from ..skills.radio import PlayError
from ..speech.opus import Encoder

RATE, FRAME_MS = 24000, 60
BITRATE = 64000       # music; the libopus default (~21 kbps here) sounded thin (2026-12-06)
FIRST_AUDIO_S = 8.0   # a station that sends no audio within this is skipped
READ_TIMEOUT_S = 6.0   # a live station silent this long has stalled (15 before 2026-12-06: long silences)
# Silence goes out only when the speaker is about to run out of what was already sent (it hangs up on a stream
# silent ~5 s). 2026-12-07: "nothing sent for 0.3 s" padded the station's ordinary pauses between bursts with
# 0.4 s of silence every 2-3 s once the speaker buffered 4 s (firmware patch): heard as the music cutting out.
KEEPALIVE_LEAD_S = 0.5
KEEPALIVE_FRAMES = 8     # 0.48 s of silence at a time (real time)
STALL_S = 5.0          # the speaker left a stream already this long without music: that station is dead
RECONNECTS = 1
RECONNECT_WAIT_S = 1.0
MAX_BAD_PACKETS = 50  # in a row
AHEAD_FRAMES = 60     # decoded audio kept ahead of sending (3.6 s)
START_LEVEL = 0.5
STREAM_WAIT_S = 10.0  # after the notify, the speaker should ask for the stream within this
PATH = "/xiaozhi/radio/"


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


# ----- Ogg Opus, written by hand: one Opus packet per page -----
def _crc_table():
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if r & 0x80000000 else (r << 1) & 0xFFFFFFFF
        table.append(r)
    return table


_CRC = _crc_table()


def ogg_page(serial, seq, granule, payload, flags=0):
    segs, n = [], len(payload)
    while n >= 255:
        segs.append(255)
        n -= 255
    segs.append(n)
    if len(segs) > 255:
        raise ValueError("packet too long for one page")
    page = bytearray(b"OggS" + struct.pack("<BBqIIIB", 0, flags, granule, serial, seq, 0, len(segs)))
    page += bytes(segs) + payload
    crc = 0
    for b in page:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[(crc >> 24) ^ b]
    page[22:26] = struct.pack("<I", crc)
    return bytes(page)


def ogg_head(serial):
    """The two header pages: OpusHead (mono, 24 kHz input) and OpusTags."""
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 312, RATE, 0, 0)
    vendor = b"voiceloop"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    return ogg_page(serial, 0, 0, head, flags=2) + ogg_page(serial, 1, 0, tags)


def probe(url, av_module=None):
    """Raise PlayError unless the station gives audio within FIRST_AUDIO_S."""
    av = av_module
    if av is None:
        import av
    container = None
    try:
        container = av.open(url, timeout=(FIRST_AUDIO_S, READ_TIMEOUT_S))
        for _ in frames(container, av):
            return
        raise PlayError("no audio")
    except PlayError:
        raise
    except Exception as e:
        raise PlayError(str(e)[:80] or type(e).__name__)
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass


def decode_station(url, name, put, stop, log):
    """Station -> 24 kHz mono float32 pieces through put(); runs until `stop` or the station is given up on.
    Returns "" when stopped, else why it ended."""
    import av
    drops = 0
    while not stop.is_set():
        container, got, why = None, False, "the stream ended"
        try:
            container = av.open(url, timeout=(FIRST_AUDIO_S, READ_TIMEOUT_S))
            resampler = av.AudioResampler(format="flt", layout="mono", rate=RATE)
            for frame in frames(container, av):
                for f in resampler.resample(frame):
                    put(np.asarray(f.to_ndarray(), np.float32).reshape(-1))
                    got = True
                if stop.is_set():
                    return ""
        except Exception as e:
            why = str(e)[:80] or type(e).__name__
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass
        if stop.is_set():
            return ""
        drops = 1 if got else drops + 1
        if drops > RECONNECTS:
            return why
        log(f"[radio: {name} dropped ({why}); reconnecting]")
        time.sleep(RECONNECT_WAIT_S)
    return ""


class DeviceMusic:
    def __init__(self, did, log=print, level=START_LEVEL, levels_file=""):
        self.did, self.log, self.level, self.levels_file = did, log, level, levels_file
        self.level = self._saved_levels().get(did, level)  # the level last set, kept across restarts (2026-12-07)
        self.url = self.now = None
        self.on = False        # music is wanted: playing now, or waiting to resume after an answer
        self.dirty = False     # play/volume changed since the stream was last started
        self.token = None      # the one stream id the speaker may fetch
        self.streaming = False
        self.sent_at = 0.0
        self.host = ""         # this server as the speaker reaches it (from its websocket request)
        self.on_drop = None    # set by the radio skill: next station after a drop
        self.spoken = queue.Queue()  # speech waiting to go into the stream (announce)
        self.last_sound = 0.0  # when the stream last carried audio
        self.lock = threading.Lock()

    @property
    def playing(self):
        return self.on

    # ----- control (called from the assistant's worker thread) -----
    def play(self, url, name):
        probe(url)
        with self.lock:
            self.url, self.now, self.on, self.dirty, self.token = url, name, True, True, None

    def stop(self):
        with self.lock:
            self.on, self.dirty, self.url, self.now, self.token = False, False, None, None, None

    def volume(self, delta):
        self.level = min(1.0, max(0.05, self.level + delta))
        self.dirty = True
        self._save_level()
        return self.level

    def _saved_levels(self):
        try:
            with open(self.levels_file) as f:
                return {k: min(1.0, max(0.05, float(v))) for k, v in json.load(f).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}  # none saved yet ("" = off), or unreadable: the default level

    def _save_level(self):
        if not self.levels_file:
            return
        levels = self._saved_levels()
        levels[self.did] = round(self.level, 3)
        try:
            tmp = self.levels_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(levels, f)
            os.replace(tmp, self.levels_file)
        except OSError as e:
            self.log(f"[radio: could not save the music level: {e}]")

    # ----- the speaker's side -----
    async def resume(self, session):
        """Tell the speaker to play the stream (it closes this conversation to do so). False when nothing to play."""
        if not (self.on and self.host and (self.dirty or not self.streaming)):
            return False
        if self.token and not self.dirty and time.time() - self.sent_at < STREAM_WAIT_S:
            return True  # the speaker was just told; a second notify would invalidate the first stream id
        self.sent_at = time.time()
        with self.lock:
            self.token, self.dirty = secrets.token_urlsafe(12), False
            token = self.token
        await session.send_json({"type": "notify", "audio_url": f"http://{self.host}{PATH}{token}.ogg"})
        self.log(f"[radio: {self.now} -> speaker {self.did} (level {self.level:.2f})]")
        return True

    def announce(self, pcm):
        """Speech (24 kHz float32) into the stream now playing, between music frames: the idle speaker has no
        conversation to say it in. False when nothing is streaming."""
        if not self.streaming:
            return False
        self.spoken.put(np.asarray(pcm, np.float32))
        return True

    def _dropped(self, name):
        """The station gave up: the radio skill moves to the next one and says so (through announce), or stops."""
        if self.on_drop:
            try:
                self.on_drop(name)
                return
            except Exception as e:
                self.log(f"[radio: finding another station failed: {e}]")
        self.stop()

    async def serve(self, request, token, web):
        """GET /xiaozhi/radio/<token>.ogg: the station as chunked Ogg Opus, volume applied as it is encoded. When
        the station dies, the next one from the same search continues in this same stream, after a spoken note."""
        with self.lock:
            if not (self.on and self.token and secrets.compare_digest(token, self.token)):
                return web.Response(status=404)
            url, name = self.url, self.now
        resp = web.StreamResponse(headers={"Content-Type": "audio/ogg", "Cache-Control": "no-store"})
        await resp.prepare(request)
        serial = int.from_bytes(secrets.token_bytes(4), "little")
        frame = RATE * FRAME_MS // 1000
        enc, pos = Encoder(RATE, FRAME_MS, BITRATE), {"seq": 2, "granule": 0}
        while not self.spoken.empty():  # left over from a stream that ended
            self.spoken.get_nowait()
        self.streaming, self.last_sound = True, time.time()

        write_lock, last_write = asyncio.Lock(), {"t": time.time()}
        played_by = {"t": time.time()}  # when the speaker will have played everything sent so far (real time)
        gap = {"start": None}  # silence filling in for music that was not ready (keepalive), since when

        async def send(pcm, sound=True):
            async with write_lock:
                if sound:
                    self.last_sound = time.time()
                    if gap["start"] is not None:
                        # Diagnostic (2026-12-07, music cutting out while the speaker never ran short): a gap
                        # here is silence the listener hears. Timestamped to line up with the speaker's log.
                        self.log(f"[radio {time.strftime('%H:%M:%S')}: {time.time() - gap['start']:.2f}s of "
                                 f"silence sent: no music was ready from the station decoder]")
                        gap["start"] = None
                for packet in enc.frames(pcm):
                    pos["granule"] += frame * 2  # Ogg Opus counts 48 kHz samples
                    await resp.write(ogg_page(serial, pos["seq"], pos["granule"], packet))
                    pos["seq"] += 1
                last_write["t"] = time.time()
                # if it already ran dry, it starts this piece now
                played_by["t"] = max(played_by["t"], last_write["t"]) + len(pcm) / RATE

        async def keepalive():
            """The speaker hangs up on a stream silent for ~5 s (2026-12-06: it left while a dead station timed out,
            before "...stopped. Playing ..." was said). Silence only once the speaker is nearly out of music: any
            silence sent is heard, so it must never go in while the speaker still has music queued."""
            hush = np.zeros(frame * KEEPALIVE_FRAMES, np.float32)
            while True:
                await asyncio.sleep(0.1)
                # a write waiting on the speaker (it reads at playback speed) is not a stall: never pad the music
                if not write_lock.locked() and played_by["t"] - time.time() < KEEPALIVE_LEAD_S:
                    if gap["start"] is None and time.time() - self.last_sound < STALL_S:  # music had been flowing
                        gap["start"] = last_write["t"]
                    await send(hush, sound=False)

        async def say_pending():
            while not self.spoken.empty():
                await send(self.spoken.get_nowait())

        alive, phase = None, {"handing_off": False}
        try:
            await resp.write(ogg_head(serial))
            alive = asyncio.create_task(keepalive())
            while True:
                why = await self._station(url, name, send, say_pending)
                if not why:
                    break
                self.log(f"[radio: {name} dropped ({why}); giving up on it]")
                phase["handing_off"] = True
                await asyncio.to_thread(self._dropped, name)
                await say_pending()
                with self.lock:
                    if not (self.on and self.url and self.url != url):
                        break
                    url, name = self.url, self.now
                    self.token, self.dirty = token, False  # this stream carries the new station
                phase["handing_off"] = False
        except ConnectionError:  # the speaker left (Jarvis, or it stopped): not an error
            self._left(name, phase["handing_off"])
            return resp
        except asyncio.CancelledError:
            self._left(name, phase["handing_off"])
            raise
        finally:
            if alive is not None:
                alive.cancel()
            self.streaming = False
            with self.lock:
                if self.token == token:
                    self.token = None
        try:
            await resp.write_eof()
        except ConnectionError:
            pass
        return resp

    def _left(self, name, handing_off=False):
        """The speaker left the stream: usually "Jarvis", and the music resumes after the answer. But if the station
        had already gone silent, resuming brings back a dead station the listener thought had ended (2026-12-06:
        Pink Floyd came back after a question about the temperature)."""
        silent = time.time() - self.last_sound
        if self.on and handing_off:  # 2026-12-06: left mid hand-off, then the next station came back after a question
            self.log(f"[radio: speaker {self.did} left the stream while {name} was being replaced: music stopped]")
            self.stop()
        elif self.on and silent > STALL_S:
            self.log(f"[radio: speaker {self.did} left the stream; {name} had been silent {silent:.0f}s: not resuming it]")
            self.stop()
        else:
            self.log(f"[radio: speaker {self.did} left the stream]")

    async def _station(self, url, name, send, say_pending):
        """One station into the stream until it ends. Returns why it was given up on, "" if stopped."""
        stop, q, result = threading.Event(), queue.Queue(AHEAD_FRAMES), {}
        pending = {"a": np.zeros(0, np.float32)}
        frame = RATE * FRAME_MS // 1000

        def put(pcm):
            buf = np.concatenate([pending["a"], pcm])
            whole = len(buf) // frame * frame
            pending["a"] = buf[whole:]
            for i in range(0, whole, frame):
                while not stop.is_set():
                    try:
                        q.put(buf[i:i + frame], timeout=0.2)
                        break
                    except queue.Full:
                        pass

        def run():
            result["why"] = decode_station(url, name, put, stop, self.log)
            try:
                q.put(None, timeout=1.0)
            except queue.Full:
                pass

        threading.Thread(target=run, daemon=True).start()
        try:
            while True:
                await say_pending()  # a timer or a note, said over a pause in the music
                try:
                    pcm = await asyncio.to_thread(q.get, True, 0.5)
                except queue.Empty:
                    continue
                if pcm is None:
                    return result.get("why", "")
                await send(pcm * self.level)
        finally:
            stop.set()
