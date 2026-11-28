"""Database, settings and the one-time import of the old files."""
import csv
import json

import pytest

from voiceloop import config
from voiceloop.db import DB, MIGRATIONS
from voiceloop.importer import import_legacy


def test_schema_version_and_reopen(tmp_path):
    db = DB(str(tmp_path / "a.db"))
    assert db.version == len(MIGRATIONS)
    db.run("INSERT INTO conversations (source, started_at) VALUES ('x', 'now')")
    db.close()
    assert DB(str(tmp_path / "a.db")).one("SELECT COUNT(*) AS n FROM conversations")["n"] == 1


def test_transaction_rolls_back(tmp_path):
    db = DB(str(tmp_path / "a.db"))
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.run("INSERT INTO conversations (source, started_at) VALUES ('x', 'now')")
            raise RuntimeError("boom")
    assert db.one("SELECT COUNT(*) AS n FROM conversations")["n"] == 0


def test_import_old_files(tmp_path):
    (tmp_path / "memory.json").write_text(json.dumps([
        {"fact": "my name is Sam", "added": "2026-11-23"},  # oldest format: no id/category
        {"id": "ab12cd34", "fact": "Sam's wife is Robin", "category": "family", "added": "2026-11-28",
         "source": "told", "heard": "Please remember my wife is Robin"}]))
    (tmp_path / "timers.json").write_text(json.dumps([{"id": "t1", "label": "pasta", "seconds": 480, "end": 2e9}]))
    with open(tmp_path / "turns.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "model", "wake_score", "heard", "stt_s", "first_word_s",
                    "last_word_to_first_word_s", "last_word_to_first_audio_s"])
        w.writerow(["2026-11-25 10:24:51", "qwen3.6:35b", "0.70", "What's my name?", "0.43", "0.29", "1.44", "2.03"])
        w.writerow(["2026-11-24 15:18:52", "qwen3.6:35b", "0.50", "(no speech)", "", "", "", ""])
    db = DB(str(tmp_path / "a.db"))
    import_legacy(db, folder=str(tmp_path), log=lambda m: None)
    facts = db.query("SELECT * FROM facts ORDER BY created_at")
    assert [(f["text"], f["category"]) for f in facts] == [("my name is Sam", "other"), ("Sam's wife is Robin", "family")]
    assert db.one("SELECT * FROM timers")["label"] == "pasta"
    turns = db.query("SELECT * FROM turns ORDER BY id")
    assert turns[0]["to_audio_s"] == 2.03 and turns[1]["handled_by"] == "no speech:headset"
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".imported") == \
        ["memory.json.imported", "timers.json.imported", "turns.csv.imported"]
    assert import_legacy(db, folder=str(tmp_path), log=lambda m: None) == []  # runs once only


def test_settings_from_toml_and_env(tmp_path):
    (tmp_path / "config.toml").write_text('home_city = "Portland, Oregon"\nfollowup_s = 6\n')
    s = config.load(str(tmp_path / "config.toml"), environ={"VOICE_MODEL": "qwen3.8:27b", "SPEAK": "0"})
    assert (s.home_city, s.followup_s, s.model, s.speak) == ("Portland, Oregon", 6.0, "qwen3.8:27b", False)
    (tmp_path / "bad.toml").write_text("colour = 1\n")
    with pytest.raises(ValueError):
        config.load(str(tmp_path / "bad.toml"), environ={})


def test_example_config_lists_every_setting_and_loads(tmp_path):
    # config.example.toml is what new users copy: it must stay in step with Settings.
    import dataclasses
    import re
    from voiceloop import HERE, config
    text = open(f"{HERE}/config.example.toml").read()
    listed = re.findall(r"^# (\w+) = ", text, re.M)
    assert listed == [f.name for f in dataclasses.fields(config.Settings)]
    uncommented = re.sub(r"^# (\w+ = )", r"\1", text, flags=re.M)
    (tmp_path / "c.toml").write_text(uncommented)
    s = config.load(str(tmp_path / "c.toml"), environ={})
    assert s == dataclasses.replace(config.Settings(), db_path=s.db_path, ha_token_file=s.ha_token_file)
    assert s.db_path == f"{HERE}/data/voiceloop.db"
