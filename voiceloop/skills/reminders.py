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
from .. import telegram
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
MONTH_NAMES = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DATE = re.compile(r"\b(?:on\s+)?(?:(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
                  r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b|"
                  r"the\s+(\d{1,2})(?:st|nd|rd|th)\b)")
# "the day before", "an hour before", "2 days before at 6 pm": when to remind, counted back from the event
BEFORE = re.compile(rf"\b(?:the\s+(day|night|morning|week)|(an?|half an?|\d+(?:\.\d+)?)\s+(minute|hour|day|week)s?)"
                    rf"\s+before\b(?:\s+at\s+(\d{{1,2}})(?::(\d{{2}}))?\s*{AMPM}?)?")
BEFORE_DAYS = {"day": (1, 9), "night": (1, 19), "morning": (1, 8), "week": (7, 9)}  # days back, default hour
UNIT_S = {"minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400}
EVENT_PROMPT = ("The user asked to be reminded ahead of an event. Name the event in a few words, as the assistant would "
                "say it back: \"my haircut\" becomes \"your haircut\", \"I have a dentist appointment\" becomes \"your "
                "dentist appointment\", \"mom's birthday\" stays \"mom's birthday\". Only the event: no dates, times or "
                "how long before. The text comes from speech-to-text and may mishear small words.\n\n"
                "They said: {said}")
EVENT_SCHEMA = {"type": "object", "properties": {"what": {"type": "string"}}, "required": ["what"]}
SMALL = {"a", "an", "the", "your", "my", "our", "of", "for", "to", "at", "on", "with"}
GENERIC = {"appointment", "meeting", "event", "trip", "visit", "reservation"}  # may be added to a named thing


def named_in(what, said):
    """The event's name uses what was said: every real word was said ('hair cut' = 'haircut', "car's" = 'car'),
    apart from generic words like 'appointment', and at least one word was said."""
    def words(s):
        return [re.sub(r"'s$", "", w) for w in re.findall(r"[a-z0-9']+", s.lower())]
    s = said.lower()
    heard, joined = set(words(s)), re.sub(r"[^a-z0-9]", "", s)
    named = [w for w in words(what) if w not in SMALL]
    said_ones = [w for w in named if w in heard or w in joined]
    return bool(said_ones) and all(w in said_ones or w in GENERIC for w in named)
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
    m = DATE.search(t)
    if m:
        day = calendar_day(m, now.date())
        if day is None:
            return None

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


def calendar_day(m, today):
    """'December 10' / 'the 5th': the next such date, today included. None if there's no such date."""
    month_word, day_n, nth = m.groups()
    try:
        if month_word:
            month = MONTH_NAMES.index(month_word[:3]) + 1
            d = dt.date(today.year, month, int(day_n))
            return d if d >= today else d.replace(year=today.year + 1)
        d = today.replace(day=int(nth))
        if d >= today:
            return d
        nxt = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
        return nxt.replace(day=int(nth))
    except ValueError:
        return None


def clock_hour(hour, minute, ap):
    """'at 6' after a day: 7-11 morning, else afternoon (as reminders read it); with am/pm as said."""
    if ap:
        return hour % 12 + (12 if ap[0] == "p" else 0), minute
    if hour >= 13 or hour == 12:
        return hour, minute
    return (hour, minute) if 7 <= hour <= 11 else (hour + 12, minute)


def before_times(event, matches):
    """When to remind for each 'the day before' / 'an hour before' phrase, counted back from `event`."""
    out = []
    for m in matches:
        named, amount, unit, hour, minute, ap = m.groups()
        if named or unit in ("day", "week"):
            days, default = BEFORE_DAYS[named] if named else (None, DEFAULT_HOUR)
            if not named:
                n = 0.5 if amount.startswith("half") else 1 if amount in ("a", "an") else float(amount)
                days = int(n * (7 if unit == "week" else 1))
            h, mi = clock_hour(int(hour), int(minute or 0), ap) if hour else (default, 0)
            out.append(dt.datetime.combine(event.date() - dt.timedelta(days=days), dt.time(h, mi)))
        else:
            n = 0.5 if amount.startswith("half") else 1 if amount in ("a", "an") else float(amount)
            out.append(event - dt.timedelta(seconds=n * UNIT_S[unit]))
    return sorted(out)


def what_to_remind(text):
    """The thing to be reminded of, in the second person: "remind me at 3 to call my mom" -> "call your mom"."""
    t = clean(text)
    m = re.search(r"\bremind me\b(.*)|\breminder\b(.*)", t)
    rest = (m.group(1) if m.group(1) is not None else m.group(2)) if m else t
    for pat in (DATE, RELATIVE, CLOCK_PREP, CLOCK_AMPM, DAY_WORDS):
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
        self.pending_event = {}  # conversation id -> "remind me the day before my haircut" waiting for the event time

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
                elif r.get("event_at"):
                    def text(n, late, what=r["text"], event=dt.datetime.fromtimestamp(r["event_at"])):
                        at = say_time(event, dt.datetime.fromtimestamp(self.ctx.clock()))
                        if late > 60:
                            return f"While I wasn't running, you had a reminder: {what} at {at}."
                        return f"Reminder: {what} at {at}."
                    rings, repeat = (1, 0) if late > 60 else (REMINDER_RINGS, REMINDER_REPEAT_S)
                else:
                    def text(n, late, what=r["text"], when=when):
                        if late > 60:
                            return f"While I wasn't running, you had a reminder at {when}: {what or 'no details'}."
                        return f"Reminder: {what}." if what else f"This is your {when} reminder."
                    rings, repeat = (1, 0) if late > 60 else (REMINDER_RINGS, REMINDER_REPEAT_S)
                self.ringer.add(r["id"], text, r["source"], rings, repeat, late=late, kind=r["kind"])
                self._to_telegram(text(1, late), r["source"])
        self.ringer.tick()

    def _to_telegram(self, message, source):
        """Every reminder and alarm also goes to Telegram, once, wherever it was set (one set from Telegram already
        rings there). Sent on a thread: it is a network call."""
        if source == "telegram" or not telegram.configured(self.ctx.settings):
            return
        threading.Thread(target=telegram.send, args=(self.ctx.settings, message), kwargs={"log": self.ctx.log},
                         daemon=True).start()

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
        if self.ringer.stop_asked(turn.text):
            self.ctx.log("(reminder/alarm silenced)")
            return ""
        conv_id = getattr(turn.conversation, "id", None)
        return self.handle(turn.text, turn.source, conv_id)

    def handle(self, text, source="", conv_id=None):
        t = text.lower()
        pending = self.pending.pop(conv_id, None) if conv_id is not None else None
        event_text = self.pending_event.pop(conv_id, None) if conv_id is not None else None
        if event_text and parse_when(text, self.now()):  # the answer to "When is your haircut?"
            return self.handle(f"{event_text} {text}", source)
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
        if SET_REMINDER.search(t) and BEFORE.search(clean(text)):
            return self._before(text, source, conv_id)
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

    def _before(self, text, source, conv_id):
        """'remind me the day before my haircut on Friday at 2': reminders counted back from the event."""
        c, now = clean(text), self.now()
        matches = list(BEFORE.finditer(c))
        rest = c
        for m in reversed(matches):
            rest = rest[:m.start()] + " " + rest[m.end():]
        # Left between the "before" phrases: "and", or "in" when speech-to-text mishears "and". Filler, not the event.
        what = self._name_event(text)
        event = parse_when(rest, now)
        if event is None:
            if conv_id is not None:
                self.pending_event[conv_id] = text
            return f"When is {what or 'it'}?"
        times = [d for d in before_times(event, matches) if d > now]
        if not times:
            return f"That time has already passed. {(what or 'It')[0].upper()}{(what or 'it')[1:]} is at " \
                   f"{say_time(event, now)}."
        if event - now > dt.timedelta(days=366):
            return "I can only set reminders up to a year ahead."
        for d in times:
            self._insert("reminder", what, d, source, event)
        return (f"Okay, I'll remind you at {' and '.join(say_time(d, now) for d in times)} about {what} at "
                f"{say_time(event, now)}.")

    def _name_event(self, said):
        """The event, named by the model ("your haircut"): free speech has too many shapes for patterns (live
        2026-11-30: the event in its own sentence; "and" heard as "in"). Kept only if its words were said."""
        try:
            got = self.ctx.llm.json(EVENT_PROMPT.format(said=said), EVENT_SCHEMA, max_tokens=40) or {}
            what = str(got.get("what") or "").strip(" .,!?")
        except Exception as e:
            self.ctx.log(f"[reminders: naming the event failed: {e}]")
            return "your event"
        if what and named_in(what, said):
            return what
        self.ctx.log(f"[reminders: model named the event {what!r}, not what was said; ignored]")
        return "your event"

    def _insert(self, kind, what, when, source, event=None):
        self.ctx.db.run("INSERT INTO reminders (id, kind, text, due_at, state, source, created_at, event_at) "
                        "VALUES (?, ?, ?, ?, 'active', ?, ?, ?)",
                        (uuid.uuid4().hex[:8], kind, what, when.timestamp(), source, now_text(),
                         event.timestamp() if event else None))

    def _add(self, kind, what, when, source):
        if when - self.now() > dt.timedelta(days=366):
            return "I can only set reminders up to a year ahead."
        self._insert(kind, what, when, source)
        at = say_time(when, self.now())
        if kind == "alarm":
            return f"Okay, alarm set for {at}."
        return f"Okay, I'll remind you to {what} at {at}." if what else f"Okay, I'll remind you at {at}."

    def _describe(self, r, now):
        at = say_time(dt.datetime.fromtimestamp(r["due_at"]), now)
        if r.get("event_at"):
            return f"{r['text']} at {say_time(dt.datetime.fromtimestamp(r['event_at']), now)} (reminder at {at})"
        return f"an alarm at {at}" if r["kind"] == "alarm" else (f"{r['text']} at {at}" if r["text"] else
                                                                  f"a reminder at {at}")

    def _describe_event(self, group, now):
        r = group[0]
        ats = " and ".join(say_time(dt.datetime.fromtimestamp(g["due_at"]), now) for g in group)
        event = say_time(dt.datetime.fromtimestamp(r["event_at"]), now)
        return f"{r['text']} at {event} (reminder{'s' if len(group) > 1 else ''} at {ats})"

    def _list(self):
        now, active = self.now(), self.active()
        if not active:
            return "You have no reminders or alarms set."
        items, events = [], {}
        for r in active:  # one line per appointment, however many reminders it has
            if r.get("event_at"):
                key = (r["text"], r["event_at"])
                if key in events:
                    events[key].append(r)
                    continue
                events[key] = [r]
                items.append(key)
            else:
                items.append(self._describe(r, now))
        items = [self._describe_event(events[i], now) if isinstance(i, tuple) else i for i in items]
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
