"""Reminders and alarms at a set time, handled in code (never left to the chat model).

    "remind me at 3 to call the vet"          "remind me in 20 minutes to check the oven"
    "remind me tomorrow at 9 am to take out the trash"      "remind me on Friday to pay rent"
    "set an alarm for 6:30" / "wake me up at 7 tomorrow"     "set an alarm for 20 minutes"
    "what reminders do I have" / "do I have any alarms"      "cancel the vet reminder" / "cancel my alarm"
    "snooze" (while an alarm rings: 9 more minutes)

Times are parsed in code. A time without am/pm means the next one coming up ("at 3" at 10 am = 3 pm today); with a
day ("tomorrow at 3"), reminders read 1-6 as afternoon and 7-11 as morning, alarms read it as morning.
"remind me to call the vet" with no time asks "When?" and takes the time from the next answer.
Stored in the `reminders` table; one due while the assistant was off is announced when it starts.
"""
import datetime as dt
import re
import threading
import time
import uuid

from ..base import Skill
from ..db import now_text
from ._ringer import Ringer
from .timers import UNIT, parse_duration, words_to_digits

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
AMPM = r"(a\.?\s?m\b\.?|p\.?\s?m\b\.?)"
CLOCK_PREP = re.compile(rf"\b(?:at|for|by|around|until)\s+(\d{{1,2}})(?:(?::|\.|\s)(\d{{2}})(?!\d))?\s*{AMPM}?")
CLOCK_AMPM = re.compile(rf"\b(\d{{1,2}})(?:(?::|\.)(\d{{2}}))?\s*{AMPM}")
RELATIVE = re.compile(rf"\b(?:in|for)\s+((?:an?|half|\d+(?:\.\d+)?)\b.{{0,30}}{UNIT}(?:\s+and\s+(?:a\s+)?half)?)")
DAY_WORDS = re.compile(r"\b(?:on\s+|next\s+|this\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
                       r"\b(tomorrow|today|tonight)\b(?:\s+(morning|afternoon|evening|night))?|"
                       r"\bthis\s+(morning|afternoon|evening)\b|\b(?:in the\s+)?(morning|afternoon|evening)\b")
DEFAULT_HOUR = 9           # "remind me tomorrow to ..." with no time
REMINDER_RINGS, REMINDER_REPEAT_S = 2, 60
ALARM_RINGS, ALARM_REPEAT_S = 5, 30
SNOOZE_S = 9 * 60

SET_REMINDER = re.compile(r"\bremind me\b|\b(set|add|create|make)\s+(me\s+)?(a\s+)?reminder\b")
SET_ALARM = re.compile(r"\b(set|add|create|make)\s+(me\s+)?(an?\s+)?alarm\b|\bwake me( up)?\b|\balarm for\b")
CANCEL = re.compile(r"\b(cancel|delete|clear|remove|turn off|stop|dismiss)\b.*\b(reminders?|alarms?)\b")
LIST = re.compile(r"\b(what|which|any|list|show|how many|do i have)\b.*\b(reminders?|alarms?)\b")
SWAP = {"my": "your", "me": "you", "i": "you", "i'm": "you're", "i'll": "you'll", "mine": "yours", "myself": "yourself"}


def clean(text):
    t = words_to_digits(text.lower().replace("-", " "))
    t = re.sub(r"\bo'?clock\b", "", t)
    t = re.sub(r"\bnoon\b", "12 pm", t)
    t = re.sub(r"\bmidnight\b", "12 am", t)
    t = re.sub(r"\bhalf past (\d{1,2})\b", r"\1:30", t)
    t = re.sub(r"\bquarter past (\d{1,2})\b", r"\1:15", t)
    t = re.sub(r"\bquarter (?:to|of) (\d{1,2})\b", lambda m: f"{(int(m.group(1)) - 2) % 12 + 1}:45", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_when(text, now, alarm=False):
    """When `text` asks for, as a datetime after `now`, or None if it names no time."""
    t = clean(text)
    m = RELATIVE.search(t)
    if m and not CLOCK_AMPM.search(t):
        secs = parse_duration(m.group(1))
        if secs:
            return now + dt.timedelta(seconds=secs)

    day, part = None, None
    for m in DAY_WORDS.finditer(t):
        weekday, rel, rel_part, this_part, bare_part = m.groups()
        if weekday:
            ahead = (WEEKDAYS.index(weekday) - now.weekday()) % 7 or 7
            day = now.date() + dt.timedelta(days=ahead)
        elif rel:
            day = now.date() + dt.timedelta(days=1 if rel == "tomorrow" else 0)
            part = part or rel_part or ("night" if rel == "tonight" else None)
        else:
            part = part or this_part or bare_part
            if this_part:
                day = now.date()

    m = CLOCK_PREP.search(t) or CLOCK_AMPM.search(t)
    if m:
        hour, minute, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "")[:1]
        if hour > 23 or minute > 59:
            return None
    elif day is not None:
        if alarm:
            return None  # an alarm needs a time
        hour, minute, ap = DEFAULT_HOUR, 0, "a"
    else:
        return None

    if ap:
        hours = [hour % 12 + (12 if ap == "p" else 0)]
    elif hour >= 13 or hour == 0:
        hours = [hour]
    elif part:
        hours = [hour % 12 + (0 if part == "morning" else 12)]
    elif day is not None:
        if alarm:
            hours = [hour % 12]
        else:
            hours = [hour % 12 if 7 <= hour <= 11 else hour % 12 + 12]
        if hour == 12:
            hours = [12]
    else:
        hours = [hour % 12, hour % 12 + 12]  # whichever comes next

    days = [day] if day is not None else [now.date(), now.date() + dt.timedelta(days=1)]
    options = sorted(dt.datetime.combine(d, dt.time(h, minute)) for d in days for h in hours)
    future = [o for o in options if o > now]
    if future:
        return future[0]
    return options[-1] + dt.timedelta(days=1)  # e.g. "today at 9" said at 10: tomorrow


def what_to_remind(text):
    """The thing to be reminded of, in the second person: "remind me at 3 to call my mom" -> "call your mom"."""
    t = clean(text)
    m = re.search(r"\bremind me\b(.*)|\breminder\b(.*)", t)
    rest = (m.group(1) if m.group(1) is not None else m.group(2)) if m else t
    for pat in (RELATIVE, CLOCK_PREP, CLOCK_AMPM, DAY_WORDS):
        rest = pat.sub(" ", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" ,.?!")
    rest = re.sub(r"^(?:(?:please|again|also)\s+)*(?:to|that|about|of|for)\s+", "", rest)
    rest = re.sub(r"\s+(please|thanks|thank you)$", "", rest).strip(" ,.?!")
    return " ".join(SWAP.get(w, w) for w in rest.split())


def say_time(when, now):
    clock = f"{when.hour % 12 or 12}" + (f":{when.minute:02d}" if when.minute else "") + \
            (" PM" if when.hour >= 12 else " AM")
    if when.hour == 12 and when.minute == 0:
        clock = "noon"
    days = (when.date() - now.date()).days
    day = ("today" if days == 0 else "tomorrow" if days == 1 else f"on {when:%A}" if days < 7
           else f"on {when:%A, %B} {when.day}")
    return f"{clock} {day}"


class Reminders(Skill):
    name = "reminders"
    priority = 12

    def __init__(self, ctx):
        super().__init__(ctx)
        self.lock = threading.RLock()
        self.ringer = Ringer(ctx)
        self.pending = {}  # conversation id -> text still waiting for a time

    def prompt(self):
        return ("Reminders, alarms and timers are set by the system when the user asks; if they ask whether you "
                "can, say yes and tell them how, e.g. 'remind me at 3 to call the vet'.")

    def now(self):
        return dt.datetime.fromtimestamp(self.ctx.clock())

    def active(self, kind=None):
        rows = self.ctx.db.query("SELECT * FROM reminders WHERE state = 'active' ORDER BY due_at")
        return [r for r in rows if kind is None or r["kind"] == kind]

    # ----- the clock -----
    def tick(self):
        with self.lock:
            now = self.ctx.clock()
            for r in self.ctx.db.query("SELECT * FROM reminders WHERE state = 'active' AND due_at <= ?", (now,)):
                self.ctx.db.run("UPDATE reminders SET state = 'done' WHERE id = ?", (r["id"],))
                late = now - r["due_at"]
                when = say_time(dt.datetime.fromtimestamp(r["due_at"]), dt.datetime.fromtimestamp(r["due_at"]))
                when = when.replace(" today", "")
                if r["kind"] == "alarm":
                    def text(n, late, when=when):
                        return (f"Your {when} alarm went off while I wasn't running." if late > 60
                                else f"It's {when}. This is your alarm.")
                    rings, repeat = (1, 0) if late > 60 else (ALARM_RINGS, ALARM_REPEAT_S)
                else:
                    def text(n, late, what=r["text"], when=when):
                        if late > 60:
                            return f"While I wasn't running, you had a reminder at {when}: {what or 'no details'}."
                        return f"Reminder: {what}." if what else f"This is your {when} reminder."
                    rings, repeat = (1, 0) if late > 60 else (REMINDER_RINGS, REMINDER_REPEAT_S)
                self.ringer.add(r["id"], text, r["source"], rings, repeat, late=late, kind=r["kind"])
        self.ringer.tick()

    def start(self):
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self.ctx.log(f"[reminder error: {e}]")
                time.sleep(0.5)
        threading.Thread(target=loop, daemon=True).start()

    def on_wake(self, source):
        if self.ringer.silence():
            self.ctx.log("(reminder/alarm silenced)")

    # ----- commands -----
    def commands(self, turn):
        conv_id = getattr(turn.conversation, "id", None)
        return self.handle(turn.text, turn.source, conv_id)

    def handle(self, text, source="", conv_id=None):
        t = text.lower()
        pending = self.pending.pop(conv_id, None) if conv_id is not None else None
        if re.fullmatch(r"\W*snooze\W*|.*\bsnooze\b.*\balarm\b.*", t):
            return self._snooze(source)
        if CANCEL.search(t):
            return self._cancel(t)
        if LIST.search(t) and not SET_REMINDER.search(t) and not SET_ALARM.search(t):
            return self._list()
        if SET_ALARM.search(t) and not SET_REMINDER.search(t):
            when = parse_when(text, self.now(), alarm=True)
            if not when:
                return "What time should I set the alarm for?"
            return self._add("alarm", "", when, source)
        if SET_REMINDER.search(t):
            what = what_to_remind(text)
            when = parse_when(text, self.now())
            if not when:
                if conv_id is not None:
                    self.pending[conv_id] = what
                return "When should I remind you?"
            return self._add("reminder", what, when, source)
        if pending is not None:  # the answer to "When should I remind you?"
            when = parse_when(text, self.now())
            if when:
                return self._add("reminder", pending, when, source)
        return None

    def _add(self, kind, what, when, source):
        if when - self.now() > dt.timedelta(days=366):
            return "I can only set reminders up to a year ahead."
        self.ctx.db.run("INSERT INTO reminders (id, kind, text, due_at, state, source, created_at) "
                        "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                        (uuid.uuid4().hex[:8], kind, what, when.timestamp(), source, now_text()))
        at = say_time(when, self.now())
        if kind == "alarm":
            return f"Okay, alarm set for {at}."
        return f"Okay, I'll remind you to {what} at {at}." if what else f"Okay, I'll remind you at {at}."

    def _describe(self, r, now):
        at = say_time(dt.datetime.fromtimestamp(r["due_at"]), now)
        return f"an alarm at {at}" if r["kind"] == "alarm" else (f"{r['text']} at {at}" if r["text"] else
                                                                  f"a reminder at {at}")

    def _list(self):
        now, active = self.now(), self.active()
        if not active:
            return "You have no reminders or alarms set."
        items = [self._describe(r, now) for r in active]
        lead = "You have " + (f"{len(items)} set: " if len(items) > 1 else "")
        return lead + (items[0] if len(items) == 1 else ", ".join(items[:-1]) + ", and " + items[-1]) + "."

    def _cancel(self, t):
        db, now = self.ctx.db, self.now()
        kind = "alarm" if re.search(r"\balarms?\b", t) and not re.search(r"\breminders?\b", t) else \
               "reminder" if re.search(r"\breminders?\b", t) and not re.search(r"\balarms?\b", t) else None
        with db.transaction():
            rang = self.ringer.silence(kind)
            active = self.active(kind)
            if not active:
                return "Okay." if rang else f"You have no {kind + 's' if kind else 'reminders or alarms'} set."
            if re.search(r"\ball\b|\bevery\b", t):
                gone = active
            else:
                ignore = {"cancel", "delete", "clear", "remove", "turn", "off", "stop", "dismiss", "the", "my", "a",
                          "reminder", "reminders", "alarm", "alarms", "for", "to", "about", "please", "that"}
                words = set(re.findall(r"[a-z0-9']+", clean(t))) - ignore
                gone = [r for r in active if words & set(re.findall(r"[a-z0-9']+", r["text"]))]
                if not gone:
                    when = parse_when(t, now, alarm=(kind == "alarm"))
                    gone = [r for r in active if when and abs(r["due_at"] - when.timestamp()) < 60]
                if not gone and len(active) == 1:
                    gone = active
                if not gone:
                    return "Which one? You have " + " and ".join(self._describe(r, now) for r in active) + "."
            for r in gone:
                db.run("UPDATE reminders SET state = 'cancelled' WHERE id = ?", (r["id"],))
        if len(gone) > 1:
            return f"Okay, cancelled all {len(gone)}."
        return f"Okay, cancelled {self._describe(gone[0], now)}."

    def _snooze(self, source):
        stopped = self.ringer.silence("alarm")
        if not stopped:
            return None if not self.ringer.silence() else "Okay."
        when = self.now() + dt.timedelta(seconds=SNOOZE_S)
        self._add("alarm", "", when, stopped[0]["source"] or source)
        return "Okay, snoozing for 9 minutes."


SKILL = Reminders
