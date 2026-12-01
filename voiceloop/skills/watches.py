"""Watches: check something on the web on a schedule and say when it changes. Handled in code.

    "watch the price of 12 Oak Street"                 "let me know if the price of 12 Oak Street changes"
    "keep an eye on <thing>, check every hour"         "watch that" (right after asking a question)
    "what are you watching"                            "stop watching Oak Street"

Checked daily unless the request names another interval (hourly at most). A check searches the web and the model
copies out the one value; code accepts it only if it is written in the results, and reports a change only once a
second check (an hour later) agrees, so one misread never becomes an alert. Stored in the `watches` table: after a
restart, a check that came due while the assistant was off runs once at start.
"""
import re
import threading
import time
import uuid

from .. import telegram
from ..base import Notice, Skill
from ..db import now_text
from .reminders import SWAP
from .timers import words_to_digits

HOUR, DAY = 3600, 86400
CONFIRM_S = HOUR          # a new value is checked again this soon before it is reported
MISSES_TO_REPORT = 3
MAX_WATCHES = 20
UNITS = {"minute": 60, "hour": HOUR, "day": DAY, "week": 7 * DAY, "month": 30 * DAY}
WORDS = {"hourly": HOUR, "daily": DAY, "nightly": DAY, "weekly": 7 * DAY, "monthly": 30 * DAY}

SET = re.compile(r"\b(keep (?:an eye|tabs) on|let me know (?:if|when|whenever)|(?:notify|alert|tell) me (?:if|when)|"
                 r"watch)\b", re.I)
CHANGE = re.compile(r"\b(chang(e|es|ed)|goes (up|down)|go (up|down)|drops?|rises?|moves?|updates?|different)\b", re.I)
NOT_WATCH = re.compile(r"\bwatch(ing)?\s+(a |an |the |some |this |that )?(movie|film|tv|television|show|game|video|"
                       r"youtube|series|episode|out)\b|\bremind me\b", re.I)
LIST = re.compile(r"\bwhat (are|things are) you (watching|keeping an eye on|tracking)\b|"
                  r"\b(list|show|any|what)\b.*\bwatch(es|ing)\b(?!\s+\w)", re.I)
STOP = re.compile(r"\b(stop|quit) (watching|tracking|keeping an eye on)\b|\b(cancel|delete|remove|clear)\b.*\bwatch(es)?\b",
                  re.I)
EVERY = re.compile(r",?\s*\b(?:and\s+)?(?:check(?: it| on it)?\s+)?(?:(?:every|each|once an?)\s+(?:(\d+(?:\.\d+)?)\s+)?"
                   r"(minute|hour|day|week|month)s?|(hourly|daily|nightly|weekly|monthly))\b", re.I)
TELEGRAM = re.compile(r"\b(telegram|text me|message me)\b", re.I)
TELEGRAM_WORDS = re.compile(r",?\s*\b(?:and\s+)?(?:send me an? (?:telegram|text|message)|text me|message me)"
                            r"(?:\s+(?:on|via|by|through)\s+telegram)?(?:\s+(?:if|when) (?:it|that) changes)?\b|"
                            r"\s+(?:on|via|by|through)\s+telegram\b", re.I)
TO_TELEGRAM = re.compile(r"\b(send|put|move|forward|add)\b.*\bwatch(es)?\b.*\btelegram\b", re.I)
# "check it weekly instead", "change the Oak Street watch to hourly": a new interval for a watch that exists
RESCHEDULE = re.compile(r"\binstead\b|\b(change|make|switch|move)\b|\bthe\b.*\bwatch\b(?!\s+(the|that|it|this|for)\b)|"
                        r"\bcheck (it|that|on it)\b", re.I)
THAT = re.compile(r"(that|it|this)( (price|one|number|value|for me))?", re.I)

EXTRACT = ("Search results:\n{results}\n\nFrom these results, what is the current value of: {subject}?\n"
           "Copy the value exactly as it is written in the results (a price, a number or a short status). "
           "If the results don't clearly state it, return an empty string.")
SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}


TIMES = re.compile(r",?\s*\b(?:check(?: it)?\s+)?(twice|(\d+) times) (?:a|per|each) (day|week|month)\b", re.I)
OTHER = re.compile(r",?\s*\b(?:check(?: it)?\s+)?every other (day|week|month)\b", re.I)
# Words about how often that the patterns above can't read ("every morning", "a few times a week", "less often"):
# ask, never guess.
FREQ_HINT = re.compile(r"\b(every|each|times? (a|per|each)|often|hourly|daily|nightly|weekly|monthly|mornings?|"
                       r"evenings?|nights?|weekends?)\b", re.I)
VAGUE_TAIL = re.compile(r",?\s*\b(every|each|once|twice|a few times|several times|\d+ times|(more|less) often)\b.*$",
                        re.I)
ASK = "How often should I check? Say something like every 12 hours, daily, or weekly."


def parse_every(text):
    t = words_to_digits(text)
    m = TIMES.search(t)
    if m:
        return int(UNITS[m.group(3).lower()] / (2 if m.group(1).lower() == "twice" else int(m.group(2))))
    m = OTHER.search(t)
    if m:
        return 2 * UNITS[m.group(1).lower()]
    m = EVERY.search(t)
    if not m:
        return None
    if m.group(3):
        return WORDS[m.group(3).lower()]
    return int(float(m.group(1) or 1) * UNITS[m.group(2).lower()])


def say_every(s):
    named = {HOUR: "every hour", DAY: "daily", 7 * DAY: "weekly", 30 * DAY: "monthly"}
    if s in named:
        return named[s]
    return f"every {s // DAY} days" if s % DAY == 0 else f"every {s // HOUR} hours" if s % HOUR == 0 \
        else f"every {s // 60} minutes"


def subject_of(text):
    """'let me know if the price of my house changes, check daily' -> 'the price of your house'."""
    t = words_to_digits(text)
    for rx in (TIMES, OTHER, EVERY):
        t = rx.sub(" ", t)
    t = re.sub(r"^.*?\b(keep (an eye|tabs) on|let me know (if|when|whenever)|(notify|alert|tell) me (if|when)|watch)\s+",
               "", t, flags=re.I)
    t = re.sub(r"\s+(chang(e|es|ed)|goes (up|down)|go (up|down)|drops?|rises?|moves?|updates?|is different)\b.*$", "", t,
               flags=re.I)
    t = VAGUE_TAIL.sub("", t)
    t = re.sub(r"\s+(for me|please)\b", "", t, flags=re.I).strip(" ,.?!")
    return " ".join(SWAP.get(w.lower(), w) for w in t.split())


def from_question(q):
    """'Can you tell me the asking price for 12 Oak Street?' -> 'the asking price for 12 Oak Street'."""
    q = re.sub(r"^\s*(((can|could|would) you|please|tell me|what('s| is| are)|find|look up|check|how much is)\s+)+",
               "", q, flags=re.I)
    return " ".join(SWAP.get(w.lower(), w) for w in q.strip(" ,.?!").split())


def norm(s):
    return re.sub(r"[\s,]", "", s.lower())


def found_in(value, text):
    return 0 < len(value) <= 60 and norm(value) in norm(text)


def same(a, b):
    da, db = re.sub(r"[^\d.]", "", a or ""), re.sub(r"[^\d.]", "", b or "")
    return da == db if da and db else norm(a or "") == norm(b or "")


def number(s):
    m = re.search(r"\d[\d,]*(\.\d+)?", s or "")
    return float(m.group(0).replace(",", "")) if m else None


def change_text(subject, old, new):
    a, b = number(old), number(new)
    verb = "went up" if a is not None and b is not None and b > a else \
        "dropped" if a is not None and b is not None and b < a else "changed"
    return f"{subject[0].upper()}{subject[1:]} {verb} from {old} to {new}."


class Watches(Skill):
    name = "watches"
    priority = 13

    def __init__(self, ctx):
        super().__init__(ctx)
        self.lock = threading.Lock()
        self.pending = {}  # conversation id -> what waits for an answer to "How often should I check?"

    def enabled(self):  # every check is a web search
        return self.ctx.settings.use_tools and bool(self.ctx.settings.mcp_url)

    def active(self):
        return self.ctx.db.query("SELECT * FROM watches WHERE state = 'active' ORDER BY created_at")

    # ----- looking it up -----
    def look(self, subject):
        """(value, None), or (None, 'down') when search can't run, or (None, 'missing')."""
        from .web_search import search_args
        ws = self.ctx.skills.get("web_search")
        if not ws or not ws.enabled() or not any(t.name == "web_search" for t in ws.tools()):
            return None, "down"
        results = ws._search("web_search", search_args(subject, self.ctx.clock()))
        if results.startswith("SEARCH FAILED"):
            return None, "down"
        got = self.ctx.llm.json(EXTRACT.format(results=results, subject=subject), SCHEMA, max_tokens=60) or {}
        value = str(got.get("value") or "").strip()
        if value and not found_in(value, results):
            self.ctx.log(f"[watch: model gave {value!r} for {subject!r}, not in the results; ignored]")
            value = ""
        return (value, None) if value else (None, "missing")

    # ----- the clock -----
    def tick(self):
        with self.lock:
            now = self.ctx.clock()
            for r in self.ctx.db.query("SELECT * FROM watches WHERE state = 'active' AND next_at <= ?", (now,)):
                self.check_watch(r)

    def check_watch(self, r):
        db, now = self.ctx.db, self.ctx.clock()
        value, why = self.look(r["subject"])
        if why == "down":  # not the watch's fault: try again soon, no miss
            db.run("UPDATE watches SET next_at = ? WHERE id = ?", (now + HOUR, r["id"]))
            return
        say = None
        if value is None:
            misses = r["misses"] + 1
            db.run("UPDATE watches SET misses = ?, candidate = NULL, next_at = ?, checked_at = ? WHERE id = ?",
                   (misses, now + r["every_s"], now_text(), r["id"]))
            if misses == MISSES_TO_REPORT:
                say = (f"I couldn't find {r['subject']} the last {misses} times I checked. "
                       "It may have been taken down.")
        elif same(value, r["value"]):
            db.run("UPDATE watches SET misses = 0, candidate = NULL, next_at = ?, checked_at = ? WHERE id = ?",
                   (now + r["every_s"], now_text(), r["id"]))
        elif r["candidate"] and same(value, r["candidate"]):  # seen twice: real
            say = change_text(r["subject"], r["value"], value)
            db.run("UPDATE watches SET value = ?, candidate = NULL, misses = 0, next_at = ?, checked_at = ?, "
                   "last_change = ? WHERE id = ?", (value, now + r["every_s"], now_text(), f"{now_text()}: {say}",
                                                    r["id"]))
        else:  # new value seen once: check again soon before saying anything
            self.ctx.log(f"[watch: {r['subject']!r} reads {value!r} (was {r['value']!r}); confirming]")
            db.run("UPDATE watches SET candidate = ?, misses = 0, next_at = ?, checked_at = ? WHERE id = ?",
                   (value, now + min(CONFIRM_S, r["every_s"]), now_text(), r["id"]))
        if say:
            self.ctx.notify(Notice(say, source=r["source"]))
            if r["telegram"]:
                telegram.send(self.ctx.settings, say, log=self.ctx.log)

    def start(self):
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self.ctx.log(f"[watch error: {e}]")
                time.sleep(30)
        threading.Thread(target=loop, daemon=True).start()

    # ----- commands -----
    def commands(self, turn):
        asked = turn.conversation.user_texts()
        return self.handle(turn.text, turn.source, previous=asked[-2] if len(asked) > 1 else None, say=turn.say,
                           conv_id=getattr(turn.conversation, "id", None))

    def _ask(self, conv_id, item):
        if conv_id is not None:
            self.pending[conv_id] = item
        return ASK

    def handle(self, text, source="", previous=None, say=None, conv_id=None):
        pend = self.pending.pop(conv_id, None) if conv_id is not None else None
        if pend and parse_every(text) and not SET.search(text):  # the answer to "How often should I check?"
            if pend[0] == "new":
                return self._add(pend[1], parse_every(text), pend[2], source, say)
            return self._reschedule(pend[1], parse_every(text))
        if STOP.search(text):
            return self._stop(text)
        if LIST.search(text):
            return self._list()
        if TO_TELEGRAM.search(text):
            return self._to_telegram(text)
        if RESCHEDULE.search(text) and not NOT_WATCH.search(text) and (parse_every(text) or FREQ_HINT.search(text)):
            if parse_every(text) or not self.active():
                return self._reschedule(text)
            return self._ask(conv_id, ("change", text))
        tg = bool(TELEGRAM.search(text))
        text = TELEGRAM_WORDS.sub("", re.sub(r"\btelegram me\b", "let me know", text, flags=re.I))
        m = SET.search(text)
        if not m or NOT_WATCH.search(text):
            return None
        if not m.group(1).lower().startswith("watch") and not CHANGE.search(text) and not parse_every(text):
            return None  # "let me know when you're ready" is not a watch
        subject = subject_of(text)
        if THAT.fullmatch(subject or "it"):
            if not previous:
                return "What should I watch?"
            subject = from_question(previous)
        every = parse_every(text)
        if every is None and FREQ_HINT.search(text):
            return self._ask(conv_id, ("new", subject, tg))
        return self._add(subject, every or DAY, tg, source, say)

    def _add(self, subject, every, tg, source, say=None):
        note = ""
        if every < HOUR:
            every, note = HOUR, " Hourly is as often as I check."
        if len(self.active()) >= MAX_WATCHES:
            return f"I'm already watching {MAX_WATCHES} things. Stop one first."
        if tg and not telegram.configured(self.ctx.settings):
            return "Telegram isn't set up on this computer, so I didn't set the watch. Ask without Telegram to watch it here."
        if say:
            say("Let me check.")
        value, why = self.look(subject)
        if why == "down":
            return "Web search isn't working right now, so I can't set up a watch."
        if not value:
            return f"I couldn't find {subject} right now, so I'm not watching it."
        self.ctx.db.run("INSERT INTO watches (id, subject, every_s, value, next_at, state, source, created_at, "
                        "checked_at, telegram) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
                        (uuid.uuid4().hex[:8], subject, every, value, self.ctx.clock() + every, source, now_text(),
                         now_text(), int(tg)))
        where = " and send changes to Telegram" if tg else ""
        return f"Okay, I'll check {subject} {say_every(every)}{where}. It's {value} now.{note}"

    def _pick(self, text, extra=()):
        """The watches `text` names (by a word of their subject), or all of them if there's only one."""
        rows = self.active()
        ignore = {"stop", "quit", "watching", "tracking", "keeping", "an", "eye", "on", "cancel", "delete", "remove",
                  "clear", "the", "my", "a", "watch", "watches", "for", "of", "please", "that", "price", "it", *extra}
        words = set(re.findall(r"[a-z0-9']+", text.lower())) - ignore
        named = [r for r in rows if words & set(re.findall(r"[a-z0-9']+", r["subject"].lower()))]
        return named or (rows if len(rows) == 1 else []), rows

    def _reschedule(self, text, every=None):
        every, note = every or parse_every(text) or DAY, ""  # DAY only when nothing is watched (answer: not watching)
        if every < HOUR:
            every, note = HOUR, " Hourly is as often as I check."
        words = {"check", "change", "make", "switch", "move", "to", "instead", "every", "each", "once", "hourly", "daily",
                 "nightly", "weekly", "monthly", "hour", "hours", "day", "days", "week", "weeks", "month", "months",
                 "minute", "minutes", "now", "so", "only", "less", "more", "often", "twice", "times", "other"}
        gone, rows = self._pick(re.sub(r"\d+", " ", text), words)
        if not rows:
            return "I'm not watching anything."
        if len(gone) != 1:
            return "Which one? I'm watching " + " and ".join(r["subject"] for r in rows) + "."
        r = gone[0]
        self.ctx.db.run("UPDATE watches SET every_s = ?, next_at = ? WHERE id = ?",
                        (every, self.ctx.clock() + every, r["id"]))
        return f"Okay, I'll check {r['subject']} {say_every(every)} now.{note}"

    def _to_telegram(self, text):
        if not telegram.configured(self.ctx.settings):
            return "Telegram isn't set up on this computer."
        gone, rows = self._pick(text, {"send", "put", "move", "forward", "add", "to", "telegram", "too", "also"})
        if not rows:
            return "I'm not watching anything."
        if not gone:
            return "Which one? I'm watching " + " and ".join(r["subject"] for r in rows) + "."
        for r in gone:
            self.ctx.db.run("UPDATE watches SET telegram = 1 WHERE id = ?", (r["id"],))
        return f"Okay, changes to {' and '.join(r['subject'] for r in gone)} will go to Telegram too."

    def _list(self):
        rows = self.active()
        if not rows:
            return "I'm not watching anything."
        items = [f"{r['subject']}, {r['value']}, checked {say_every(r['every_s'])}"
                 + (", with Telegram alerts" if r["telegram"] else "") for r in rows]
        return "I'm watching " + ("; ".join(items[:-1]) + "; and " + items[-1] if len(items) > 1 else items[0]) + "."

    def _stop(self, text):
        gone, rows = self._pick(text)
        if not rows:
            return "I'm not watching anything."
        if re.search(r"\b(all|everything|every)\b", text, re.I):
            gone = rows
        if not gone:
            return "Which one? I'm watching " + " and ".join(r["subject"] for r in rows) + "."
        for r in gone:
            self.ctx.db.run("UPDATE watches SET state = 'stopped' WHERE id = ?", (r["id"],))
        return (f"Okay, I stopped watching {gone[0]['subject']}." if len(gone) == 1
                else f"Okay, I stopped all {len(gone)} watches.")

    def prompt(self):
        rows = self.active()
        if not rows:
            return ""
        lines = [f"- {r['subject']}: {r['value']} (checked {say_every(r['every_s'])}"
                 + ("; changes are also sent to the user's Telegram" if r["telegram"] else "; changes are only spoken")
                 + (f"; last change {r['last_change']}" if r["last_change"] else "") + ")" for r in rows]
        return ("Things you are watching for the user, checked automatically in the background (the user starts and "
                "stops these by voice; you can't change them):\n" + "\n".join(lines))


SKILL = Watches
