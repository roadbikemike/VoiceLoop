"""Timers, handled in code (never left to the chat model).

    "set a timer for 10 minutes" / "set a pasta timer for an hour and a half"
    "how much time is left" / "what timers do I have"
    "cancel the pasta timer" / "cancel all timers"

Timers live in the `timers` table, so they survive restarts and every front end sees the same ones. A clock thread
ticks twice a second; a due timer sends a Notice to the front end that set it (alarm + "Your pasta timer is
done."), repeating every REPEAT_S up to RINGS times. Saying the wake word silences it (on_wake).
"""
import re
import threading
import time
import uuid

from ..base import Skill
from ..db import now_text
from ._ringer import Ringer

MAX_S = 24 * 3600
RINGS, REPEAT_S = 3, 30

ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
        "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
        "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
UNIT = r"(seconds?|secs?|minutes?|mins?|hours?|hrs?)"
UNIT_S = {"s": 1, "m": 60, "h": 3600}


def words_to_digits(text):
    tens = "|".join(TENS)
    ones = "|".join(ONES)
    text = re.sub(rf"\b({tens})[ -]({'|'.join(k for k in ONES if 0 < ONES[k] < 10)})\b",
                  lambda m: str(TENS[m.group(1)] + ONES[m.group(2)]), text)
    text = re.sub(rf"\b({tens})\b", lambda m: str(TENS[m.group(1)]), text)
    return re.sub(rf"\b({ones})\b", lambda m: str(ONES[m.group(1)]), text)


def parse_duration(text):
    """Seconds in "10 minutes", "an hour and a half", "ninety seconds", "1 hour 30 minutes"; None if there is none."""
    t = words_to_digits(text.lower().replace("-", " "))
    t = re.sub(rf"(?<!and a )(?<!and )\bhalf\s+(?:an?\s+)?{UNIT}", r"0.5 \1", t)  # "half an hour"
    t = re.sub(rf"\b(?:a|an)\s+{UNIT}", r"1 \1", t)                                 # "an hour" -> "1 hour"
    t = re.sub(rf"(\d+(?:\.\d+)?)\s+and\s+(?:a\s+)?half\s+{UNIT}",                # "2 and a half minutes"
               lambda m: f"{float(m.group(1)) + 0.5} {m.group(2)}", t)
    t = re.sub(rf"(\d+(?:\.\d+)?)\s*{UNIT}\s+and\s+(?:a\s+)?half\b",             # "1 hour and a half"
               lambda m: f"{float(m.group(1)) + 0.5} {m.group(2)}", t)
    parts = re.findall(rf"(\d+(?:\.\d+)?)\s*{UNIT}", t)
    total = sum(float(n) * UNIT_S[u[0]] for n, u in parts)
    return int(round(total)) or None


def units(seconds):
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return [(h, "hour"), (m, "minute"), (s, "second")]


def say_duration(seconds, adjective=False):
    """'1 hour 30 minutes'; adjective form for names: '10 minute'."""
    parts = [f"{n} {u}" + ("" if n == 1 or adjective else "s") for n, u in units(seconds) if n]
    return " ".join(parts) or "0 seconds"


def say_remaining(seconds):
    seconds = max(0, int(round(seconds)))
    if seconds >= 600:
        seconds = (seconds // 60) * 60  # over ten minutes: seconds are noise
    return say_duration(seconds)


def timer_name(t):
    return f"{t['label']} timer" if t["label"] else f"{say_duration(t['seconds'], adjective=True)} timer"


class Timers(Skill):
    name = "timers"
    priority = 10

    def __init__(self, ctx):
        super().__init__(ctx)
        self.lock = threading.RLock()
        self.ringer = Ringer(ctx)

    @property
    def ringing(self):
        return self.ringer.ringing

    def active(self):
        return self.ctx.db.query("SELECT * FROM timers WHERE state = 'active' ORDER BY ends_at")

    # ----- the clock -----
    def tick(self):
        """Move due timers to ringing and ring those that are due. Called twice a second by the thread."""
        with self.lock:
            now = self.ctx.clock()
            for t in self.ctx.db.query("SELECT * FROM timers WHERE state = 'active' AND ends_at <= ?", (now,)):
                self.ctx.db.run("UPDATE timers SET state = 'done' WHERE id = ?", (t["id"],))
                name = timer_name(t)

                def text(n, late, name=name):
                    return (f"Your {name} went off {say_duration(late)} ago, while I wasn't running." if late > 5
                            else f"Your {name} is done.")
                self.ringer.add(t["id"], text, t["source"], RINGS, REPEAT_S, late=now - t["ends_at"], kind="timer")
        self.ringer.tick()

    def start(self):
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self.ctx.log(f"[timer error: {e}]")
                time.sleep(0.5)
        threading.Thread(target=loop, daemon=True).start()

    def silence(self):
        """Stop ringing. Returns True if something was ringing."""
        return bool(self.ringer.silence())

    def on_wake(self, source):
        if self.silence():
            self.ctx.log("(timer alarm silenced)")

    # ----- commands -----
    def commands(self, turn):
        if self.ringer.stop_asked(turn.text):
            self.ctx.log("(timer alarm silenced)")
            return ""  # silence is the answer, like stopping the music
        return self.handle(turn.text, turn.source)

    def handle(self, text, source=""):
        t = text.lower()
        if re.search(r"\btimers?\b", t) and re.search(r"\b(cancel|delete|clear|remove|stop|turn off|dismiss)\b", t):
            return self._cancel(t)
        asks_left = re.search(r"\bhow (much time|long)\b.*\b(left|remaining)\b|\btime (left|remaining)\b", t)
        if re.search(r"\b(what|which|any|list|how many)\b.*\btimers?\b", t) or \
                (asks_left and (self.active() or "timer" in t)):
            return self._list()
        if re.search(r"\btimers?\b", t):
            seconds = parse_duration(t)
            if seconds and re.search(r"\b(set|start|make|create|put|begin|run)\b|\btimers? (for|of)\b|"
                                     rf"\d\s*{UNIT} timer", t):
                return self._set(t, seconds, source)
        return None

    def _set(self, t, seconds, source):
        if seconds > MAX_S:
            return "I can set timers up to 24 hours."
        m = re.search(r"\b(?:a|an|the|my)\s+(.+?)\s+timer\b", t)
        label = m.group(1).strip() if m else ""
        if not label or re.search(rf"\d|{UNIT}|\bhalf\b", label):
            label = ""  # "10 minute" is a duration, not a name
        timer = {"id": uuid.uuid4().hex[:6], "label": label, "seconds": seconds}
        self.ctx.db.run("INSERT INTO timers (id, label, seconds, ends_at, state, source, created_at) "
                        "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                        (timer["id"], label, seconds, self.ctx.clock() + seconds, source, now_text()))
        return f"Okay, {timer_name(timer)}, {say_duration(seconds)}, starting now." if label else \
               f"Okay, {say_duration(seconds, adjective=True)} timer, starting now."

    def _list(self):
        active = self.active()
        if not active:
            return "You have no timers running."
        now = self.ctx.clock()
        items = [f"{timer_name(t)} with {say_remaining(t['ends_at'] - now)} left" for t in active]
        a = "a " if len(items) == 1 else ""
        return f"You have {a}" + (items[0] if len(items) == 1 else ", ".join(items[:-1]) + ", and " + items[-1]) + "."

    def _cancel(self, t):
        db = self.ctx.db
        with db.transaction():
            rang = self.silence()
            active = self.active()
            if not active:
                return "Okay." if rang else "You have no timers running."
            if re.search(r"\ball\b|\bevery\b", t):
                gone = active
            else:
                seconds = parse_duration(t)
                gone = [x for x in active if x["label"] and x["label"] in t] or \
                       [x for x in active if seconds and x["seconds"] == seconds]
                if not gone and len(active) == 1:
                    gone = active
                if not gone:
                    return f"Which one? You have {' and '.join(timer_name(x) for x in active)}."
            for x in gone:
                db.run("UPDATE timers SET state = 'cancelled' WHERE id = ?", (x["id"],))
        return "Okay, cancelled " + (timer_name(gone[0]) if len(gone) == 1 else f"all {len(gone)} timers") + "."


SKILL = Timers
