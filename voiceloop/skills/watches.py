"""Watches: check something on the web on a schedule and say when it changes.

The model understands the request and calls a tool (add_watch, stop_watches, change_watch, watch_details,
list_watches); the code acts and its report is the reply (base.Said), so the model can't claim an action it didn't
take. check() holds any sentence that says a watch was started or stopped when no watch tool ran.
Chosen over regex commands after tools/watch_tools_test.py, 2026-12-01: 69/69 runs on its cases against 54/72.

Checked daily unless asked otherwise (hourly at most). A check searches the web and the model copies out the one
value; code accepts it only if it is written in the results, only from the pages the watch was set up on, and
reports a change only once a second check (an hour later) agrees, so one misread never becomes an alert. Stored in
the `watches` table: after a restart, a check that came due while the assistant was off runs once at start.
"""
import re
import threading
import time
import uuid

from .. import telegram
from ..base import Notice, Said, Skill, Tool
from ..db import now_text

HOUR, DAY = 3600, 86400
CONFIRM_S = HOUR          # a new value is checked again this soon before it is reported
MISSES_TO_REPORT = 3
MAX_WATCHES = 20
WATCH_TOOLS = ("add_watch", "stop_watches", "change_watch", "watch_details", "list_watches")
# Messages about a watch: the automatic search before the model must not run on them (it hands the model a price,
# and the model then says it is watching without calling the tool).
ABOUT_WATCH = re.compile(r"\bwatch(es|ing)?\b|keep an eye|let me know (if|when)|(notify|alert|tell) me (if|when)", re.I)

EXTRACT = ("Search results:\n{results}\n\nFrom these results, what is the current value of: {subject}?\n"
           "Copy the value exactly as it is written in the results (a price, a number or a short status). "
           "If the results don't clearly state it, return an empty string.")
SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}

def say_every(s):
    named = {HOUR: "every hour", DAY: "daily", 7 * DAY: "weekly", 30 * DAY: "monthly"}
    if s in named:
        return named[s]
    return f"every {s // DAY} days" if s % DAY == 0 else f"every {s // HOUR} hours" if s % HOUR == 0 \
        else f"every {s // 60} minutes"



HEAD = re.compile(r"^\[.*?\] \(.*?\) (https?://\S+)\n", re.S)


def blocks(results):
    """[(url, text)] for each result in the search text (see web_search.condense); [] if it has no links."""
    out = []
    for part in results.split("\n\n"):
        m = HEAD.match(part)
        if m:
            out.append((m.group(1), part))
    return out


def domain(url):
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", url).split("/")[0].lower())


def say_sources(urls):
    names = list(dict.fromkeys(domain(u) for u in urls))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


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
    prompt_changes = 3  # each check updates a watched value
    priority = 13

    def __init__(self, ctx):
        super().__init__(ctx)
        self.lock = threading.Lock()
        self.here = threading.local()  # the source of the turn this thread is answering

    def enabled(self):  # every check is a web search
        return self.ctx.settings.use_tools and bool(self.ctx.settings.mcp_url)

    def active(self):
        return self.ctx.db.query("SELECT * FROM watches WHERE state = 'active' ORDER BY created_at")

    # ----- looking it up -----
    def look(self, subject, sources=()):
        """(value, None, urls), or (None, 'down', []) when search can't run, or (None, 'missing', []).
        urls: the pages whose text contains the value. With saved `sources` (page links), only results from those
        sites count: a number from anywhere else is ignored, so a different site can't change the reading."""
        from .web_search import search_args
        ws = self.ctx.skills.get("web_search")
        if not ws or not ws.enabled() or not any(t.name == "web_search" for t in ws.tools()):
            return None, "down", []
        results = ws._search("web_search", search_args(subject, self.ctx.clock()))
        if results.startswith("SEARCH FAILED"):
            return None, "down", []
        pages = blocks(results)
        if sources and pages:
            sites = {domain(u) for u in sources}
            pages = [(u, t) for u, t in pages if domain(u) in sites]
            if not pages:
                self.ctx.log(f"[watch: {subject!r}: none of the results are from {say_sources(sources)}]")
                return None, "missing", []
            results = "\n\n".join(t for _, t in pages)
        got = self.ctx.llm.json(EXTRACT.format(results=results, subject=subject), SCHEMA, max_tokens=60) or {}
        value = str(got.get("value") or "").strip()
        if value and not found_in(value, results):
            self.ctx.log(f"[watch: model gave {value!r} for {subject!r}, not in the results; ignored]")
            value = ""
        if not value:
            return None, "missing", []
        urls = list(dict.fromkeys(u for u, t in pages if found_in(value, t)))[:3]
        return value, None, urls

    # ----- the clock -----
    def tick(self):
        with self.lock:
            now = self.ctx.clock()
            for r in self.ctx.db.query("SELECT * FROM watches WHERE state = 'active' AND next_at <= ?", (now,)):
                self.check_watch(r)

    def check_watch(self, r):
        db, now = self.ctx.db, self.ctx.clock()
        saved = (r["sources"] or "").split()
        value, why, urls = self.look(r["subject"], saved)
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
            if urls and not saved:  # a watch from before sources were kept: remember where the same value is read
                db.run("UPDATE watches SET sources = ? WHERE id = ?", ("\n".join(urls), r["id"]))
        elif r["candidate"] and same(value, r["candidate"]):  # seen twice: real
            say = change_text(r["subject"], r["value"], value)
            db.run("UPDATE watches SET value = ?, candidate = NULL, misses = 0, next_at = ?, checked_at = ?, "
                   "last_change = ?, sources = ? WHERE id = ?", (value, now + r["every_s"], now_text(),
                                                                  f"{now_text()}: {say}", "\n".join(urls) or None,
                                                                  r["id"]))
        else:  # new value seen once: check again soon before saying anything
            self.ctx.log(f"[watch: {r['subject']!r} reads {value!r} (was {r['value']!r}); confirming]")
            db.run("UPDATE watches SET candidate = ?, misses = 0, next_at = ?, checked_at = ? WHERE id = ?",
                   (value, now + min(CONFIRM_S, r["every_s"]), now_text(), r["id"]))
        if say:
            links = "".join(f"\n{u}" for u in urls) if value is not None else ""  # read aloud they'd be noise
            self.ctx.notify(Notice(say + (links if r["source"] == "telegram" else ""), source=r["source"]))
            if r["telegram"] and r["source"] != "telegram":  # set from Telegram: notify already sends it there
                telegram.send(self.ctx.settings, say + links, log=self.ctx.log)

    def start(self):
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self.ctx.log(f"[watch error: {e}]")
                time.sleep(30)
        threading.Thread(target=loop, daemon=True).start()
    def _add(self, subject, every, tg, source):
        note = ""
        if every < HOUR:
            every, note = HOUR, " Hourly is as often as I check."
        for r in self.active():
            if norm(r["subject"]) == norm(subject):
                return (f"I'm already watching {subject}: it's {r['value']}, checked {say_every(r['every_s'])}. "
                        "Stop it first if you want to start it again.")
        if len(self.active()) >= MAX_WATCHES:
            return f"I'm already watching {MAX_WATCHES} things. Stop one first."
        if tg and not telegram.configured(self.ctx.settings):
            return "Telegram isn't set up on this computer, so I didn't set the watch. Ask without Telegram to watch it here."
        value, why, urls = self.look(subject)
        if why == "down":
            return "Web search isn't working right now, so I can't set up a watch."
        if not value:
            return f"I couldn't find {subject} right now, so I'm not watching it."
        self.ctx.db.run("INSERT INTO watches (id, subject, every_s, value, next_at, state, source, created_at, "
                        "checked_at, telegram, sources) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)",
                        (uuid.uuid4().hex[:8], subject, every, value, self.ctx.clock() + every, source, now_text(),
                         now_text(), int(tg), "\n".join(urls) or None))
        where = " and send changes to Telegram" if tg else ""
        found = f", from {say_sources(urls)}" if urls else ""
        return f"Okay, I'll check {subject} {say_every(every)}{where}. It's {value} now{found}.{note}"

    def _list(self):
        rows = self.active()
        if not rows:
            return "I'm not watching anything."
        items = [f"{r['subject']}, {r['value']}, checked {say_every(r['every_s'])}"
                 + (", with Telegram alerts" if r["telegram"] else "") for r in rows]
        return "I'm watching " + ("; ".join(items[:-1]) + "; and " + items[-1] if len(items) > 1 else items[0]) + "."

    # ----- the model's side -----
    def before_llm(self, turn):
        self.here.source = turn.source
        self.here.did = set()

    def _did(self):
        if not hasattr(self.here, "did"):
            self.here.did = set()
        return self.here.did

    def _row(self, wid):
        rows = [r for r in self.active() if r["id"] == wid]
        return rows[0] if rows else None

    def _bad_id(self):  # plain text, not Said: the model reads it and tries again with a real id
        return "No watch has that id. Valid ids: " + "; ".join(f"{r['id']} = {r['subject']}" for r in self.active())

    def tools(self):
        def add_watch(subject, every_hours=24, telegram=False):
            before = len(self.active())
            reply = self._add(subject, int(float(every_hours) * HOUR), bool(telegram), getattr(self.here, "source", ""))
            if len(self.active()) > before:
                self._did().add("start")
            return Said(reply)

        def stop_watches(watch_ids, several_on_purpose=False):
            ids = [watch_ids] if isinstance(watch_ids, str) else list(watch_ids)
            done = [r for r in (self._row(i) for i in ids) if r]
            if not done:
                return self._bad_id()
            if len(done) > 1 and not several_on_purpose:  # "stop watching" is not "stop all": the model must ask
                return ("The user did not clearly ask for more than one. Ask which one they mean: "
                        + "; ".join(f"{r['subject']}" for r in self.active()))
            self._did().add("stop")
            for r in done:
                self.ctx.db.run("UPDATE watches SET state = 'stopped' WHERE id = ?", (r["id"],))
            return Said(f"Okay, I stopped watching {done[0]['subject']}." if len(done) == 1
                        else f"Okay, I stopped all {len(done)} watches.")

        def change_watch(watch_id, every_hours=None, telegram=None):
            r = self._row(watch_id)
            if not r:
                return self._bad_id()
            self._did().add("change")
            if every_hours:
                self.ctx.db.run("UPDATE watches SET every_s = ? WHERE id = ?",
                                (max(HOUR, int(float(every_hours) * HOUR)), r["id"]))
            if telegram is not None:
                if telegram and not _telegram_ready(self.ctx.settings):
                    return Said("Telegram isn't set up on this computer.")
                self.ctx.db.run("UPDATE watches SET telegram = ? WHERE id = ?", (int(bool(telegram)), r["id"]))
            r = self._row(watch_id)
            return Said(f"Okay, {r['subject']} is checked {say_every(r['every_s'])}"
                        f"{' and changes go to Telegram' if r['telegram'] else ''}.")

        def watch_details(watch_id):
            r = self._row(watch_id)
            if not r:
                return self._bad_id()
            urls = (r["sources"] or "").split()
            src = f"reading it from {say_sources(urls)}" if urls else "searching the web for it"
            return Said(f"{r['subject']} is {r['value']}, checked {say_every(r['every_s'])}, {src}.")

        def list_watches():
            return Said(self._list())

        ids = {"type": "string", "description": "a watch id from the list of watches in your instructions"}
        spec = [("add_watch", "Start watching something on the web (a price or a status) and check it on a schedule. "
                              "subject: what to watch, e.g. 'the price of 12 Oak Street'.",
                 {"subject": {"type": "string"}, "every_hours": {"type": "number", "description": "default 24"},
                  "telegram": {"type": "boolean", "description": "also send changes to Telegram"}}, ["subject"],
                 add_watch, True),
                ("stop_watches", "Stop one or more watches. Pass every id for 'both' or 'all'. several_on_purpose: true only "
                                 "if the user clearly asked for more than one (both, all, every, or named each).",
                 {"watch_ids": {"type": "array", "items": {"type": "string"}},
                  "several_on_purpose": {"type": "boolean"}}, ["watch_ids"], stop_watches, False),
                ("change_watch", "Change how often a watch is checked, or turn Telegram alerts on or off for it.",
                 {"watch_id": ids, "every_hours": {"type": "number"}, "telegram": {"type": "boolean"}}, ["watch_id"],
                 change_watch, False),
                ("watch_details", "Say what a watch is, its value, how often and which site it reads.",
                 {"watch_id": ids}, ["watch_id"], watch_details, False),
                ("list_watches", "List everything being watched.", {}, [], list_watches, False)]
        return [Tool(n, d, {"type": "object", "properties": p, "required": req}, fn, filler=f)
                for n, d, p, req, fn, f in spec]

    STOPPED = re.compile(r"\b(no longer watching|stopped (watching|the|all)|removed the|cancell?ed the|"
                         r"(i('ve| have)|been|were|was|has|have) (stopped|removed|cancell?ed))\b", re.I)
    STARTED = re.compile(r"\b(now watching|set up a watch|started (a )?watch|i('ve| have) set (up )?a watch|"
                         r"i('ll| will) (watch|monitor|keep an eye)|i('m| am) (now )?(watching|monitoring))\b", re.I)

    def check(self, turn, sentence):
        """The model says a watch was started or stopped, but the code did not do that this turn (no tool ran, or
        the tool refused): not true. 'I'm watching <a watch that exists>' is true, so it passes."""
        if not re.search(r"\bwatch|\bmonitor", sentence, re.I):
            return None  # about something else (a timer, the music): not ours to judge
        did = self._did()
        if self.STOPPED.search(sentence) and "stop" not in did:
            return "Sorry, I didn't change any watches."
        if self.STARTED.search(sentence) and "start" not in did:
            mine = {w for r in self.active() for w in re.findall(r"[a-z0-9]{3,}", r["subject"].lower())} - {
                "the", "price", "for", "and"}
            if not mine & set(re.findall(r"[a-z0-9]{3,}", sentence.lower())):
                return "Sorry, I didn't start a watch. Tell me what to watch and I'll set it up."
        return None

    def prompt(self):
        rows = self.active()
        lines = [f"- id {r['id']}: {r['subject']}, now {r['value']}, checked {say_every(r['every_s'])}"
                 + (", changes sent to Telegram" if r["telegram"] else "")
                 + (f", read from {say_sources(r['sources'].split())}" if r["sources"] else "")
                 + (f", last change {r['last_change']}" if r["last_change"] else "") for r in rows]
        return ("Watches: things you check on the web for the user in the background (a price, a status). "
                + ("Right now:\n" + "\n".join(lines) if lines else "None right now.") + "\n"
                "Start, stop or change a watch ONLY by calling a watch tool, and never say you did something you did "
                "not call a tool for. For 'both' or 'all', pass every id. If it is not clear which watch they mean, "
                "ask which one instead of guessing. If they name something you are not watching, say you are not "
                "watching it. Watches are for things to track on the web, not for TV, movies or sports to enjoy.")


def _telegram_ready(settings):
    return telegram.configured(settings)


SKILL = Watches
