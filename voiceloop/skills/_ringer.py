"""Shared by timers and reminders: ring something now and repeat it until it is silenced or has rung enough.
(Modules starting with "_" are helpers, not skills.)"""
import threading

from ..base import Notice
from .radio import BARE_STOP


class Ringer:
    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.RLock()
        self.ringing = []

    def add(self, key, text_fn, source, rings, repeat_s, late=0.0, kind=""):
        """Ring `text_fn(n, late)` now, then every repeat_s seconds, `rings` times in all."""
        with self.lock:
            self.ringing.append({"key": key, "kind": kind, "text": text_fn, "source": source, "rings": rings,
                                 "repeat": repeat_s, "late": late, "n": 0, "next": self.ctx.clock()})

    def tick(self):
        with self.lock:
            now = self.ctx.clock()
            due = [r for r in self.ringing if r["next"] <= now]
            for r in due:
                r["n"] += 1
                r["next"] = now + r["repeat"]
                if r["n"] >= r["rings"]:
                    self.ringing.remove(r)
        for r in due:  # outside the lock: delivering a notice can take seconds (speech)
            self.ctx.notify(Notice(r["text"](r["n"], r["late"] if r["n"] == 1 else 0), source=r["source"], alarm=True,
                                    ring=r["n"]))

    def stop_asked(self, text):
        """A bare "stop" (or "enough") while something rings silences it. Typed or spoken after the wake word, it is
        the answer to the alarm, so nothing else answers it. True if it did; False when nothing rings."""
        if self.ringing and BARE_STOP.fullmatch(text.lower().strip(" .!,?")):
            self.silence()
            return True
        return False

    def silence(self, kind=None):
        """Stop ringing (all, or one kind). Returns what was ringing."""
        with self.lock:
            stopped = [r for r in self.ringing if kind is None or r["kind"] == kind]
            self.ringing = [r for r in self.ringing if r not in stopped]
            return stopped
