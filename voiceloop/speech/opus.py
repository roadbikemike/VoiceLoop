"""Opus audio for room devices, straight from libopus (`brew install opus`) through ctypes.
(opuslib, the usual wrapper, hasn't been updated since 2018 and warns on Python 3.13.)"""
import ctypes
import ctypes.util
import os
import platform
import sys

import numpy as np

APPLICATION_AUDIO = 2049  # speech and music; the voice we send
SET_BITRATE, GET_BITRATE = 4002, 4003
# opus_encoder_ctl is variadic. On Apple Silicon, variadic arguments go on the stack, and ctypes passes them in
# registers: six unused ints fill the remaining argument registers so the real value lands on the stack.
_VARIADIC_PAD = 6 if sys.platform == "darwin" and platform.machine() == "arm64" else 0
_PATHS = ["/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib"]
_lib = None


def lib():
    global _lib
    if _lib is None:
        for p in [ctypes.util.find_library("opus"), *_PATHS]:
            if p and (os.path.exists(p) or not os.path.isabs(p)):
                try:
                    _lib = ctypes.CDLL(p)
                    break
                except OSError:
                    pass
        if _lib is None:
            raise OSError("libopus not found: run `brew install opus`")
        c_int_p = ctypes.POINTER(ctypes.c_int)
        _lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, c_int_p]
        _lib.opus_decoder_create.restype = ctypes.c_void_p
        _lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                     ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
        _lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        _lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, c_int_p]
        _lib.opus_encoder_create.restype = ctypes.c_void_p
        _lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
                                     ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int32]
        _lib.opus_encode.restype = ctypes.c_int32
        _lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
    return _lib


class Decoder:
    """Opus packets -> float32 mono at `rate`."""

    def __init__(self, rate=16000):
        err = ctypes.c_int()
        self.state = lib().opus_decoder_create(rate, 1, ctypes.byref(err))
        if err.value != 0 or not self.state:
            raise RuntimeError(f"opus decoder: error {err.value}")
        self.buf = (ctypes.c_int16 * (rate * 120 // 1000))()  # longest Opus frame: 120 ms

    def decode(self, packet: bytes) -> np.ndarray:
        n = lib().opus_decode(self.state, packet, len(packet), self.buf, len(self.buf), 0)
        if n < 0:
            raise ValueError(f"opus decode: error {n}")
        return np.frombuffer(self.buf, np.int16, n).astype(np.float32) / 32768.0

    def __del__(self):
        if getattr(self, "state", None):
            lib().opus_decoder_destroy(self.state)


class Encoder:
    """float32 mono at `rate` -> Opus packets of `frame_ms` each (the last one padded with silence)."""

    def __init__(self, rate=24000, frame_ms=60, bitrate=None):
        err = ctypes.c_int()
        self.state = lib().opus_encoder_create(rate, 1, APPLICATION_AUDIO, ctypes.byref(err))
        if err.value != 0 or not self.state:
            raise RuntimeError(f"opus encoder: error {err.value}")
        if bitrate:  # default (None): libopus picks ~21-25 kbps at 24 kHz mono, fine for voice, thin for music
            self._ctl(SET_BITRATE, ctypes.c_int(bitrate))
            got = ctypes.c_int()
            self._ctl(GET_BITRATE, ctypes.byref(got))
            if got.value != bitrate:
                raise RuntimeError(f"opus encoder: asked for {bitrate} bps, got {got.value}")
        self.frame = rate * frame_ms // 1000
        self.out = (ctypes.c_ubyte * 4000)()

    def _ctl(self, request, arg):
        n = lib().opus_encoder_ctl(ctypes.c_void_p(self.state), ctypes.c_int(request),
                                   *[ctypes.c_int(0)] * _VARIADIC_PAD, arg)
        if n != 0:
            raise RuntimeError(f"opus encoder ctl {request}: error {n}")

    def frames(self, audio):
        pcm = (np.clip(np.asarray(audio, np.float32), -1, 1) * 32767).astype(np.int16)
        pcm = np.concatenate([pcm, np.zeros(-len(pcm) % self.frame, np.int16)])
        for i in range(0, len(pcm), self.frame):
            chunk = np.ascontiguousarray(pcm[i:i + self.frame])
            n = lib().opus_encode(self.state, chunk.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)), self.frame,
                                  self.out, len(self.out))
            if n < 0:
                raise ValueError(f"opus encode: error {n}")
            yield bytes(self.out[:n])

    def __del__(self):
        if getattr(self, "state", None):
            lib().opus_encoder_destroy(self.state)
