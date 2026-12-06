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
import queue
import secrets
import struct
import threading
import time

import numpy as np

from ..skills.radio import PlayError
from ..speech.opus import Encoder

RATE, FRAME_MS = 24000, 60
FIRST_AUDIO_S = 8.0   # a station that sends no audio within this is skipped
READ_TIMEOUT_S = 15.0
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
    def __init__(self, did, log=print, level=START_LEVEL):
        self.did, self.log, self.level = did, log, level
        self.url = self.now = None
        self.on = False        # music is wanted: playing now, or waiting to resume after an answer
        self.dirty = False     # play/volume changed since the stream was last started
        self.token = None      # the one stream id the speaker may fetch
        self.streaming = False
        self.sent_at = 0.0
        self.host = ""         # this server as the speaker reaches it (from its websocket request)
        self.on_drop = None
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
        return self.level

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

    async def serve(self, request, token, web):
        """GET /xiaozhi/radio/<token>.ogg: the station as chunked Ogg Opus, volume applied as it is encoded."""
        with self.lock:
            if not (self.on and self.token and secrets.compare_digest(token, self.token)):
                return web.Response(status=404)
            url, name = self.url, self.now
        resp = web.StreamResponse(headers={"Content-Type": "audio/ogg", "Cache-Control": "no-store"})
        await resp.prepare(request)
        serial = int.from_bytes(secrets.token_bytes(4), "little")
        stop, q, result = threading.Event(), queue.Queue(AHEAD_FRAMES), {}
        self.streaming = True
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
        enc, seq, granule = Encoder(RATE, FRAME_MS), 2, 0
        try:
            await resp.write(ogg_head(serial))
            while True:
                try:
                    pcm = await asyncio.to_thread(q.get, True, 0.5)
                except queue.Empty:
                    continue
                if pcm is None:
                    break
                for packet in enc.frames(pcm * self.level):
                    granule += frame * 2  # Ogg Opus counts 48 kHz samples
                    await resp.write(ogg_page(serial, seq, granule, packet))
                    seq += 1
        except ConnectionResetError:  # the speaker left (Jarvis, or it stopped): not an error
            self.log(f"[radio: speaker {self.did} left the stream]")
            return resp
        except asyncio.CancelledError:
            self.log(f"[radio: speaker {self.did} left the stream]")
            raise
        finally:
            stop.set()
            self.streaming = False
            with self.lock:
                if self.token == token:
                    self.token = None
        if result.get("why"):
            self.log(f"[radio: {name} dropped ({result['why']}); giving up on it]")
            self.stop()
        try:
            await resp.write_eof()
        except ConnectionResetError:
            pass
        return resp
