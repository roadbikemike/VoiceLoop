"""One-time import of the old flat files (memory.json, timers.json, turns.csv) into the database.
Runs automatically when they exist; each file is then renamed to <name>.imported (never deleted)."""
import csv
import json
import os
import time
import uuid

from . import HERE
from .db import now_text

CATEGORIES = {"you", "family", "preferences", "home", "projects", "other"}


def import_legacy(db, folder=HERE, log=print):
    done = []
    path = os.path.join(folder, "memory.json")
    if os.path.exists(path):
        with open(path) as f:
            facts = json.load(f)
        with db.transaction():
            change = (db.one("SELECT COALESCE(MAX(change_id), 0) + 1 AS n FROM fact_events") or {"n": 1})["n"]
            for x in facts:
                fid = x.get("id") or uuid.uuid4().hex[:8]
                when = (x.get("added") or time.strftime("%F")) + " 00:00:00"
                db.run("INSERT OR IGNORE INTO facts (id, text, category, source, heard, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (fid, x["fact"].strip().rstrip("."), x.get("category") if x.get("category") in CATEGORIES
                        else "other", x.get("source", "told"), x.get("heard", ""), when, when))
                db.run("INSERT INTO fact_events (change_id, fact_id, action, new_text, reason, at) "
                       "VALUES (?, ?, 'import', ?, 'memory.json', ?)", (change, fid, x["fact"], now_text()))
        os.rename(path, path + ".imported")
        done.append(f"{len(facts)} notes")

    path = os.path.join(folder, "timers.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                timers = json.load(f)
        except ValueError:
            timers = []
        with db.transaction():
            for t in timers:
                db.run("INSERT OR IGNORE INTO timers (id, label, seconds, ends_at, state, source, created_at) "
                       "VALUES (?, ?, ?, ?, 'active', 'headset', ?)",
                       (t["id"], t.get("label", ""), t["seconds"], t["end"], now_text()))
        os.rename(path, path + ".imported")
        done.append(f"{len(timers)} timers")

    path = os.path.join(folder, "turns.csv")
    if os.path.exists(path):
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))

        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        with db.transaction():
            for r in rows:
                heard = r.get("heard", "")
                db.run("INSERT INTO turns (at, model, heard, handled_by, wake_score, stt_s, first_word_s, to_audio_s) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (r.get("time", ""), r.get("model"), "" if heard == "(no speech)" else heard,
                        "no speech:headset" if heard == "(no speech)" else "imported", num(r.get("wake_score")),
                        num(r.get("stt_s")), num(r.get("first_word_s")), num(r.get("last_word_to_first_audio_s"))))
        os.rename(path, path + ".imported")
        done.append(f"{len(rows)} logged turns")
    if done:
        log(f"[imported into the database: {', '.join(done)}; old files renamed *.imported]")
    return done
