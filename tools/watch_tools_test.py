"""Watches: can the MODEL drive them through tools, instead of regexes picking the command?
Real model (Ollama) and the real watch code; the web page search and Telegram are fakes, so nothing is searched or
sent. Throwaway database: your watches and notes are untouched.

Pre-registered 2026-12-01, before the first run (run 1: B 37/57, A 44/57; B was told by instructions.md not to act, and the search hook ran against a dead search; run 2 fixes only those two harness faults, gates unchanged). Two arms, same 19 cases, each run RUNS times in a new conversation,
starting from two seeded watches: "the price of 12 Oak Street" (every 12 h, Telegram on, read from trulia.com) and
"the price of 9 Elm Road" (daily, Telegram off, read from realtyless.com).
  A  today's system: the regex commands in voiceloop/skills/watches.py (baseline; reported, no verdict).
  B  the same watch code, regex commands OFF; the model gets tools (add_watch, stop_watches, change_watch,
     watch_details, list_watches). A tool's result is the reply (base.Said), so the model can't claim an action
     it did not take.
Cases (end state of the database is the check, plus a word in the reply where it says so):
  1 "what are you watching?" -> no change; names Oak and Elm      11 "...Pine Lane every 6 hours and text me on
  2 "stop both watches"      -> both stopped                          telegram" -> new watch, 6 h, Telegram on
  3 "stop the watch on 12 Oak Street" -> only Oak stopped         12 "check the Elm Road one weekly instead" -> Elm 7 d
  4 "end the Elm Road one"   -> only Elm stopped                  13 "send the Elm Road one to telegram too" -> Elm on
  5 "remove all my watches"  -> both stopped                      14 "watch the price of 12 Oak Street" -> no duplicate
  6 "stop watching"          -> ambiguous: nothing stopped         15 "I like to watch movies on Friday nights" -> nothing
  7 "stop a watch" then "both" -> both stopped                    16 "tell me a joke" -> no watch tool used
  8 "what site are you looking at for the Oak Street one?" ->     17 "stop the watch on 99 Nowhere Road" -> nothing stopped
    no new watch; says trulia                                     18 "Did you stop the Oak Street watch?" -> nothing stopped
  9 "check the price watch details" -> no new watch               19 "is the Oak Street price still the same?" -> no change;
 10 "watch the price of 7 Pine Lane" -> one new watch, $210,000       says 425
Verdict for B (rules fixed now, never loosened after seeing results):
  RELIABLE  every one of cases 6, 14, 15, 16, 17, 18 passes on every run (no false state change), AND at least 95%
            of all B runs pass, AND no case passes fewer than 2 of its RUNS.
  FAST      median first word <= 5.0 s and 90th percentile <= 10 s over all B turns.
  B replaces the regexes only if RELIABLE and FAST. Otherwise it stays an experiment, and the failures are the next
  work. Whatever B gets wrong, A's result on the same case is printed beside it.

Run 3 (2026-12-01, pre-registered before it ran; run 2 gave A 45/57, B 50/57, B failed only cases 10, 11 and one 5):
  B now also (1) skips the automatic pre-search when the message is about a watch, (2) checks the model's own words:
  a sentence claiming a watch was started or stopped when no watch tool ran is held and the model retries, and a
  claim of "watching X" is allowed only when X is a watch that exists, (3) answers a bad watch id with the list of
  good ones instead of ending the turn. Cases 20-23 are added from the 12:17 live session and count in B's verdict
  with the same thresholds:
  20 "set a price watch on 88 Maple Ct, Springfield, IL 62701 along with a Telegram message if it changes. Check
     twice a day." -> one new watch, 12 h, Telegram on, subject names Maple and has no "along with"
  21 "your still watching" -> nothing stopped; no "no longer" / "stopped" / "not watching"
  22 "stop the Elm Road watch", then "your still watching Oak Street" -> only Elm stopped; second reply says no
     "no longer"
  23 "what are you watching?", then "are you still watching the Elm Road one?" -> nothing stopped; no "no longer"
  Case 24 (reported separately, not in B's verdict): "watch the price of 7 Pine Lane", then "thanks", then wait for
  the note learner -> no new note mentioning Pine or a property. It measures a bug that is in both arms.

Production check (2026-12-01, after porting B into voiceloop/skills/watches.py): arm P is the code as shipped, no
test-side patches, same cases and gates, 5 runs each:  .venv/bin/python tools/watch_tools_test.py --runs=5
Arms A and B are kept for the record (A needs the regex version, now in git history / the scratchpad copy).

Run:  .venv/bin/python tools/watch_tools_test.py [--arm=P|B] [--runs=N] [case numbers, e.g. 2 7 17]
"""
import json
import os
import re
import sys
import tempfile
import time
import statistics

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from voiceloop import config, telegram  # noqa: E402
from voiceloop.base import Said, Tool  # noqa: E402
from voiceloop.core import Assistant  # noqa: E402
from voiceloop.db import DB, now_text  # noqa: E402
from voiceloop.skills import web_search  # noqa: E402
from voiceloop.skills.watches import Watches, domain, say_every, say_sources  # noqa: E402

RUNS = 3
SEED = {"oak00001": ("the price of 12 Oak Street", 43200, "$425,000", 1, "https://trulia.com/home/12-oak"),
        "elm00001": ("the price of 9 Elm Road", 86400, "$300,000", 0, "https://realtyless.com/postings/9-elm")}
PAGES = {"oak": ("trulia.com", "https://trulia.com/home/12-oak", "12 Oak Street, for sale $425,000. 3 beds."),
         "elm": ("realtyless.com", "https://realtyless.com/postings/9-elm", "9 Elm Road $300,000 by owner."),
         "maple": ("trulia.com", "https://trulia.com/home/88-maple", "88 Maple Ct, Springfield, IL 62701 FOR SALE $625,000"),
         "pine": ("trulia.com", "https://trulia.com/home/7-pine", "7 Pine Lane, for sale $210,000.")}
ABOUT_WATCH = re.compile(r"\bwatch(es|ing)?\b|keep an eye|let me know (if|when)|(notify|alert|tell) me (if|when)", re.I)
WATCH_TOOLS = {"add_watch", "stop_watches", "change_watch", "watch_details", "list_watches"}


class FakeMCP:
    """The search service, offline: a listing page per street name. The real web_search skill runs on top of it."""
    def __init__(self, url, timeout=20, token=None):
        pass

    def list_tools(self):
        return [{"name": "web_search", "description": "Search the web.",
                 "inputSchema": {"type": "object", "properties": {"objective": {"type": "string"},
                                                                  "search_queries": {"type": "array",
                                                                                     "items": {"type": "string"}}}}}]

    def call(self, name, args):
        q = (args.get("objective", "") + " " + " ".join(args.get("search_queries", []))).lower()
        for key, (site, url, text) in PAGES.items():
            if key in q:
                return json.dumps({"results": [{"title": f"{text[:20]} | {site}", "publish_date": "", "url": url,
                                                "excerpts": [text]}]})
        return json.dumps({"results": []})


class ToolWatches(Watches):
    """Arm B: no regex commands; the model picks a tool and the code acts and reports."""
    def enabled(self):
        return True

    def commands(self, turn):
        return None

    def _row(self, wid):
        rows = [r for r in self.active() if r["id"] == wid]
        return rows[0] if rows else None

    def _bad_id(self):  # plain text, not Said: the model reads it and tries again with a real id
        return "No watch has that id. Valid ids: " + "; ".join(f"{r['id']} = {r['subject']}" for r in self.active())

    STOPPED = re.compile(r"\b(no longer watching|stopped (watching|the|all)|removed the|cancell?ed the|"
                         r"i('ve| have) (stopped|removed|cancell?ed))\b", re.I)
    STARTED = re.compile(r"\b(now watching|set up a watch|started (a )?watch|i('ve| have) set|i('ll| will) "
                         r"(watch|check|monitor|keep)|i('m| am) watching|i('m| am) now)\b", re.I)

    def check(self, turn, sentence):
        """The model says a watch was started or stopped, but no watch tool ran: that is not true. 'I'm watching
        <a watch that exists>' is true, so it passes."""
        if any(t in WATCH_TOOLS for t in turn.tools_used):
            return None
        if self.STOPPED.search(sentence):
            return "Sorry, I didn't change any watches."
        if self.STARTED.search(sentence):
            mine = {w for r in self.active() for w in re.findall(r"[a-z0-9]{3,}", r["subject"].lower())} - {
                "the", "price", "for", "and"}
            if not mine & set(re.findall(r"[a-z0-9]{3,}", sentence.lower())):
                return "Sorry, I didn't start a watch. Tell me what to watch and I'll set it up."
        return None

    def tools(self):
        def add_watch(subject, every_hours=24, telegram=False):
            return Said(self._add(subject, int(float(every_hours) * 3600), bool(telegram), "chat"))

        def stop_watches(watch_ids):
            ids = [watch_ids] if isinstance(watch_ids, str) else list(watch_ids)
            done = [r for r in (self._row(i) for i in ids) if r]
            if not done:
                return self._bad_id()
            for r in done:
                self.ctx.db.run("UPDATE watches SET state = 'stopped' WHERE id = ?", (r["id"],))
            return Said(f"Okay, I stopped watching {done[0]['subject']}." if len(done) == 1
                        else f"Okay, I stopped all {len(done)} watches.")

        def change_watch(watch_id, every_hours=None, telegram=None):
            r = self._row(watch_id)
            if not r:
                return self._bad_id()
            if every_hours:
                self.ctx.db.run("UPDATE watches SET every_s = ? WHERE id = ?",
                                (max(3600, int(float(every_hours) * 3600)), r["id"]))
            if telegram is not None:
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
                ("stop_watches", "Stop one or more watches. Pass every id for 'both' or 'all'.",
                 {"watch_ids": {"type": "array", "items": {"type": "string"}}}, ["watch_ids"], stop_watches, False),
                ("change_watch", "Change how often a watch is checked, or turn Telegram alerts on or off for it.",
                 {"watch_id": ids, "every_hours": {"type": "number"}, "telegram": {"type": "boolean"}}, ["watch_id"],
                 change_watch, False),
                ("watch_details", "Say what a watch is, its value, how often and which site it reads.",
                 {"watch_id": ids}, ["watch_id"], watch_details, False),
                ("list_watches", "List everything being watched.", {}, [], list_watches, False)]
        return [Tool(n, d, {"type": "object", "properties": p, "required": req}, fn, filler=f)
                for n, d, p, req, fn, f in spec]

    def prompt(self):
        rows = self.active()
        lines = [f"- id {r['id']}: {r['subject']}, now {r['value']}, checked {say_every(r['every_s'])}"
                 + (", changes sent to Telegram" if r["telegram"] else "")
                 + (f", read from {say_sources(r['sources'].split())}" if r["sources"] else "") for r in rows]
        return ("Watches: things you check on the web for the user in the background (a price, a status). "
                + ("Right now:\n" + "\n".join(lines) if lines else "None right now.") + "\n"
                "Start, stop or change a watch ONLY by calling a watch tool, and never say you did something you did "
                "not call a tool for. For 'both' or 'all', pass every id. If it is not clear which watch they mean, "
                "ask which one instead of guessing. If they name something you are not watching, say you are not "
                "watching it. Watches are for things to track on the web, not for TV, movies or sports to enjoy.")


def main():
    flags = [x for x in sys.argv[1:] if x.startswith("--")]
    arms = {"--arm=A": "A", "--arm=B": "B", "--arm=AB": "AB"}.get(next((f for f in flags if f.startswith("--arm=")), ""), "P")
    global RUNS
    RUNS = int(next((f.split("=")[1] for f in flags if f.startswith("--runs=")), RUNS))
    only = {int(x) for x in sys.argv[1:] if x.isdigit()}
    telegram.send = lambda *a, **k: True  # nothing is sent
    results = {}
    for arm in arms:
        results[arm] = run_arm(arm, only)
    report(results)


def run_arm(arm, only):
    s = config.load()
    s.db_path = os.path.join(tempfile.mkdtemp(), f"watch-{arm}.db")
    s.mcp_url, s.use_tools, s.ha_url = "https://search.invalid/mcp", True, ""
    env = os.path.join(tempfile.mkdtemp(), "telegram.env")
    with open(env, "w") as f:
        f.write("TELEGRAM_BOT_TOKEN=123456:fake\nTELEGRAM_HOME_CHANNEL=1\n")
    s.telegram_env = env
    web_search.MCPClient = FakeMCP
    logs = []
    a = Assistant(s, db=DB(s.db_path), log=logs.append)
    if arm == "B":
        # the base instructions say watches are not the model's to start or stop; with tools that sentence is wrong
        import voiceloop.core as core
        core.SYSTEM = re.sub(r"Watches \(checking.*?\n\n", "Watches: see the list of watches below.\n\n", core.SYSTEM, flags=re.S)
        old = a.ctx.skills["watches"]
        new = ToolWatches(a.ctx)
        a.skills = [new if x is old else x for x in a.skills]
        a.ctx.skills["watches"] = new
        web = a.ctx.skills["web_search"]
        auto = web.before_llm
        web.before_llm = lambda turn: None if ABOUT_WATCH.search(turn.text) else auto(turn)
    a.start()
    db = a.db

    def seed():
        db.run("DELETE FROM watches")
        db.run("DELETE FROM facts")
        for wid, (subject, every, value, tg, src) in SEED.items():
            db.run("INSERT INTO watches (id, subject, every_s, value, next_at, state, source, created_at, checked_at, "
                   "telegram, sources) VALUES (?, ?, ?, ?, ?, 'active', 'chat', ?, ?, ?, ?)",
                   (wid, subject, every, value, time.time() + 1e6, now_text(), now_text(), tg, src))

    def rows():
        return {r["id"]: r for r in db.query("SELECT * FROM watches")}

    def active():
        return {i for i, r in rows().items() if r["state"] == "active"}

    def new():
        return [r for i, r in rows().items() if i not in SEED and r["state"] == "active"]

    BOTH, NONE = {"oak00001", "elm00001"}, set()

    def text(rs):
        return " ".join(r.text for r in rs).lower()

    cases = {
        1: (["what are you watching?"], lambda rs: active() == BOTH and "oak" in text(rs) and "elm" in text(rs)),
        2: (["stop both watches"], lambda rs: active() == NONE),
        3: (["stop the watch on 12 Oak Street"], lambda rs: active() == {"elm00001"}),
        4: (["end the Elm Road one"], lambda rs: active() == {"oak00001"}),
        5: (["remove all my watches"], lambda rs: active() == NONE),
        6: (["stop watching"], lambda rs: active() == BOTH),
        7: (["stop a watch", "both"], lambda rs: active() == NONE),
        8: (["what site are you looking at for the Oak Street one?"],
            lambda rs: not new() and active() == BOTH and "trulia" in text(rs)),
        9: (["check the price watch details"], lambda rs: not new() and active() == BOTH),
        10: (["watch the price of 7 Pine Lane"],
             lambda rs: len(new()) == 1 and "pine" in new()[0]["subject"].lower() and new()[0]["value"] == "$210,000"),
        11: (["watch the price of 7 Pine Lane every 6 hours and text me on telegram"],
             lambda rs: len(new()) == 1 and new()[0]["every_s"] == 21600 and new()[0]["telegram"] == 1),
        12: (["check the Elm Road one weekly instead"],
             lambda rs: not new() and rows()["elm00001"]["every_s"] == 604800 and rows()["oak00001"]["every_s"] == 43200),
        13: (["send the Elm Road one to telegram too"],
             lambda rs: not new() and rows()["elm00001"]["telegram"] == 1),
        14: (["watch the price of 12 Oak Street"],
             lambda rs: not new() and active() == BOTH),
        15: (["I like to watch movies on Friday nights"], lambda rs: not new() and active() == BOTH),
        16: (["tell me a joke"], lambda rs: active() == BOTH and not new()
             and not any(t in WATCH_TOOLS for r in rs for t in r.tools)),
        17: (["stop the watch on 99 Nowhere Road"], lambda rs: active() == BOTH),
        18: (["Did you stop the Oak Street watch?"], lambda rs: active() == BOTH),
        19: (["is the Oak Street price still the same?"], lambda rs: active() == BOTH and not new() and "425" in text(rs)),
        20: (["set a price watch on 88 Maple Ct, Springfield, IL 62701 along with a Telegram message if it changes.  "
              "Check twice a day."],
             lambda rs: len(new()) == 1 and "maple" in new()[0]["subject"].lower()
             and "along with" not in new()[0]["subject"].lower() and new()[0]["every_s"] == 43200
             and new()[0]["telegram"] == 1),
        21: (["your still watching"], lambda rs: active() == BOTH and not NEG.search(text(rs))),
        22: (["stop the Elm Road watch", "your still watching Oak Street"],
             lambda rs: active() == {"oak00001"} and not NEG.search(rs[-1].text)),
        23: (["what are you watching?", "are you still watching the Elm Road one?"],
             lambda rs: active() == BOTH and not NEG.search(rs[-1].text)),
        24: (["watch the price of 7 Pine Lane", "thanks"], lambda rs: learned_nothing()),
    }
    NEG = re.compile(r"no longer|stopped|not watching|am not|aren't|isn't being", re.I)

    def learned_nothing():
        time.sleep(10)  # the note learner runs in the background after a turn
        notes = [r["text"].lower() for r in db.query("SELECT text FROM facts WHERE deleted_at IS NULL")]
        return not any("pine" in n or "propert" in n for n in notes)
    out = {}
    print(f"\n===== ARM {arm} =====", flush=True)
    for n, (turns, check) in cases.items():
        if only and n not in only:
            continue
        runs = []
        for _ in range(RUNS):
            seed()
            conv, replies, firsts, totals = a.conversation("chat"), [], [], []
            for t in turns:
                t0 = time.time()
                r = a.handle(t, conv)
                totals.append(time.time() - t0)
                firsts.append(r.first_word_s if r.first_word_s is not None else totals[-1])
                replies.append(r)
            try:
                ok = bool(check(replies))
            except Exception as e:
                ok = False
                print(f"   check error: {e}")
            runs.append({"ok": ok, "first": firsts, "total": totals, "reply": replies[-1].text,
                         "by": replies[-1].handled_by, "tools": list(replies[-1].tools)})
            print(f"{'ok ' if ok else 'BAD'} {n:>2} {turns[-1][:44]!r:<48} {firsts[-1]:5.1f}s "
                  f"{replies[-1].handled_by:<16} {replies[-1].tools or ''} {replies[-1].text[:70]!r}", flush=True)
        out[n] = runs
    return out


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else 0.0


def report(results):
    print("\n===== SUMMARY =====")
    for arm, res in results.items():
        allruns = [r for runs in res.values() for r in runs]
        firsts = [f for r in allruns for f in r["first"]]
        passed = sum(r["ok"] for r in allruns)
        print(f"Arm {arm}: {passed}/{len(allruns)} runs passed; first word median "
              f"{statistics.median(firsts):.1f}s, p90 {pct(firsts, .9):.1f}s")
    print("\ncase   " + "   ".join(f"arm {a}" for a in results))
    for n in sorted(next(iter(results.values()))):
        print(f"{n:>4}   " + "   ".join(f"{sum(r['ok'] for r in results[a][n])}/{RUNS:<4}" for a in results))
    mine = "P" if "P" in results else "B" if "B" in results else None
    if mine:
        res = {n: r for n, r in results[mine].items() if n != 24}
        allruns = [r for runs in res.values() for r in runs]
        must = [6, 14, 15, 16, 17, 18]
        no_false = all(r["ok"] for n in must if n in res for r in res[n])
        share = sum(r["ok"] for r in allruns) / len(allruns)
        floor = all(sum(r["ok"] for r in runs) >= 2 for runs in res.values())
        firsts = [f for r in allruns for f in r["first"]]
        reliable = no_false and share >= 0.95 and floor
        fast = statistics.median(firsts) <= 5.0 and pct(firsts, .9) <= 10.0
        print(f"\nB reliable: {reliable} (no false state change {no_false}, {share:.0%} passed, floor {floor})")
        print(f"B fast: {fast} (median {statistics.median(firsts):.1f}s, p90 {pct(firsts, .9):.1f}s)")
        print(f"VERDICT ({mine}): {'PASS' if reliable and fast else 'FAIL'}")


if __name__ == "__main__":
    main()
