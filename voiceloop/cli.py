"""Review and fix what the assistant keeps.

    .venv/bin/python -m voiceloop.cli memory list           notes, grouped
    .venv/bin/python -m voiceloop.cli memory forget Leo     delete notes matching the words (undoable)
    .venv/bin/python -m voiceloop.cli memory history        recent changes to notes
    .venv/bin/python -m voiceloop.cli memory undo           revert the most recent change
    .venv/bin/python -m voiceloop.cli timers                running timers
    .venv/bin/python -m voiceloop.cli reminders             reminders and alarms
    .venv/bin/python -m voiceloop.cli turns [N]             the last N logged turns (default 15)
"""
import sys

from . import config
from .base import Context
from .db import DB
from .importer import import_legacy
from .skills.memory import CATEGORIES, CATEGORY_TITLES, Memory
from .skills.timers import Timers, say_remaining, timer_name


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    s = config.load()
    db = DB(s.db_path)
    import_legacy(db)
    ctx = Context(s, db, None, __import__("time").time, print, lambda n: None)
    what, rest = (argv[0] if argv else ""), argv[1:]
    if what == "memory":
        mem, cmd = Memory(ctx), (rest[0] if rest else "list")
        if cmd == "list":
            facts = mem.facts()
            for cat in CATEGORIES:
                for f in (f for f in facts if f["category"] == cat):
                    print(f"{CATEGORY_TITLES[cat]:<18} {f['text']}   ({f['source']}, {f['created_at'][:10]})")
            print(f"\n{len(facts)} notes in {s.db_path}")
        elif cmd == "forget" and len(rest) > 1:
            gone = mem.forget(" ".join(rest[1:]))
            print("Forgot: " + "; ".join(gone) if gone else "Nothing matched.")
        elif cmd == "history":
            for e in reversed(mem.history()):
                print(f"{e['at']}  #{e['change_id']:<4} {e['action']:<8} {(e['new_text'] or e['old_text'] or '')[:70]}"
                      f"{'  (undone)' if e['undone'] else ''}")
        elif cmd == "undo":
            print(mem.undo())
        else:
            print(__doc__)
    elif what == "timers":
        tm = Timers(ctx)
        now = ctx.clock()
        active = tm.active()
        for t in active:
            print(f"{timer_name(t):<24} {say_remaining(t['ends_at'] - now)} left   (set on {t['source'] or '?'})")
        print(f"{len(active)} running")
    elif what == "reminders":
        import datetime as dt
        from .skills.reminders import Reminders, say_time
        rem = Reminders(ctx)
        now = dt.datetime.now()
        for r in rem.active():
            print(f"{r['kind']:<9} {say_time(dt.datetime.fromtimestamp(r['due_at']), now):<28} {r['text']}")
        print(f"{len(rem.active())} set")
    elif what == "turns":
        n = int(rest[0]) if rest else 15
        for t in reversed(db.query("SELECT * FROM turns ORDER BY id DESC LIMIT ?", (n,))):
            timing = f"to voice {t['to_audio_s']:.2f}s" if t["to_audio_s"] else ""
            print(f"{t['at']}  {(t['handled_by'] or ''):<16} {t['heard'][:60]!r:<64} {timing}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
