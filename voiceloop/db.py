"""One SQLite file for everything the assistant keeps. Thread-safe (one connection, one lock), WAL mode.
The schema is versioned with PRAGMA user_version: to change it, append to MIGRATIONS, never edit an old entry."""
import os
import sqlite3
import threading
import time
from contextlib import contextmanager


def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S")

MIGRATIONS = [
    """
    CREATE TABLE facts (
        id TEXT PRIMARY KEY, text TEXT NOT NULL, category TEXT NOT NULL, source TEXT NOT NULL,
        heard TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
    CREATE TABLE fact_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, change_id INTEGER NOT NULL, fact_id TEXT NOT NULL,
        action TEXT NOT NULL, old_text TEXT, new_text TEXT, reason TEXT, at TEXT NOT NULL,
        undone INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE timers (
        id TEXT PRIMARY KEY, label TEXT NOT NULL, seconds INTEGER NOT NULL, ends_at REAL NOT NULL,
        state TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
    CREATE TABLE conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT);
    CREATE TABLE turns (
        id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER, at TEXT NOT NULL, model TEXT,
        heard TEXT NOT NULL, reply TEXT, handled_by TEXT, tools TEXT, interrupted_by TEXT,
        wake_score REAL, stt_s REAL, first_word_s REAL, to_audio_s REAL);
    CREATE INDEX facts_live ON facts(deleted_at);
    CREATE INDEX timers_state ON timers(state, ends_at);
    CREATE INDEX turns_conv ON turns(conversation_id);
    """,
    """
    CREATE TABLE reminders (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, due_at REAL NOT NULL, state TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
    CREATE INDEX reminders_state ON reminders(state, due_at);
    """,
    """
    CREATE TABLE watches (
        id TEXT PRIMARY KEY, subject TEXT NOT NULL, every_s INTEGER NOT NULL, value TEXT NOT NULL,
        candidate TEXT, misses INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL, state TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, checked_at TEXT, last_change TEXT);
    CREATE INDEX watches_state ON watches(state, next_at);
    """,
    """
    ALTER TABLE watches ADD COLUMN telegram INTEGER NOT NULL DEFAULT 0;
    """,
    """
    ALTER TABLE reminders ADD COLUMN event_at REAL;
    """,
    """
    ALTER TABLE watches ADD COLUMN sources TEXT;
    """,
    """
    ALTER TABLE turns ADD COLUMN llm_s REAL;
    ALTER TABLE turns ADD COLUMN tool_s REAL;
    ALTER TABLE turns ADD COLUMN rounds INTEGER;
    ALTER TABLE turns ADD COLUMN level REAL;
    ALTER TABLE turns ADD COLUMN noise REAL;
    ALTER TABLE turns ADD COLUMN confidence REAL;
    ALTER TABLE turns ADD COLUMN voiced_s REAL;
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL, value REAL, detail TEXT NOT NULL DEFAULT '');
    CREATE INDEX events_kind ON events(kind, at);
    """,
]


class DB:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._depth = 0
        self.migrate()

    def migrate(self):
        with self.lock:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
                with self.transaction():  # a migration applies completely or not at all
                    for stmt in (s.strip() for s in sql.split(";")):
                        if stmt:
                            self.conn.execute(stmt)
                    self.conn.execute(f"PRAGMA user_version = {i}")

    @property
    def version(self):
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    @contextmanager
    def transaction(self):
        """All statements inside commit together or not at all. Nested use joins the outer transaction."""
        with self.lock:
            outer = self._depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
                self._depth -= 1
                if outer:
                    self.conn.execute("COMMIT")
            except BaseException:
                self._depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise

    def run(self, sql, args=()):
        """Execute a write; returns the new row id."""
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    def query(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def close(self):
        with self.lock:
            self.conn.close()
