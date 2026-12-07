"""Long-term notes about the user. Saved by code, never left to the chat model's choice.

- After each answer (in the background), a separate model call (temperature 0, JSON-schema output) reads the
  last two things the user said and returns lasting facts; code validates, de-duplicates and saves them.
- "Remember ...", "note that ...", "keep in mind ...", "forget ..." are handled immediately (commands).
- Notes live in the `facts` table; every change is recorded in `fact_events`, so any change can be undone
  (`python -m voiceloop.cli memory undo`). Deletions are soft (deleted_at), never destructive.
"""
import re
import uuid

from ..base import Skill
from ..db import now_text

CATEGORIES = ["you", "family", "preferences", "home", "projects", "other"]
CATEGORY_TITLES = {"you": "About the user", "family": "Family and people", "preferences": "Preferences",
                   "home": "Home and devices", "projects": "Projects", "other": "Other"}
STOPWORDS = {"the", "a", "an", "my", "that", "about", "is", "are", "i", "of", "to", "and", "named", "name", "has",
             "have", "user", "users", "s"}
EXPLICIT_RE = re.compile(r"\W*(?:(?:please|can you|could you|would you)\s+)*(remember|forget|(?:make a )?note|"
                         r"keep in mind|don'?t forget)\b(?:\s+(?:that|this|down))?\s*,?\s*(.+)", re.I | re.S)

SCHEMA = {"type": "object", "required": ["facts"], "properties": {"facts": {"type": "array", "items": {
    "type": "object", "required": ["fact", "category", "replaces"], "properties": {
        "fact": {"type": "string"}, "category": {"type": "string", "enum": CATEGORIES},
        "replaces": {"type": "string"}}}}}}

PROMPT = """You keep a long-term notes file about the user of a voice assistant. Current notes:
{notes}

What the user said just now (oldest first; speech-to-text can contain mistakes):
{said}

Extract NEW lasting facts the user stated about themselves, their family and people, home, preferences or projects.
Rules:
- Only what the user said. Never questions, requests, small talk, or anything true only right now (what they are
  cooking, the weather, a one-off task). Never guess or add details. Never repeat a fact already in the notes.
- A question or request states no fact: asking about the weather in a city does not mean they live there, and
  asking about a topic does not mean they like it. Only statements about themselves count.
- Asking an assistant to watch, track, look up or set something (a price, a listing, an address, how to be notified)
  states nothing about the user: watching a house's price does not mean they own it, and choosing Telegram for a
  watch is not a preference.
- If a statement is split across two lines (for example a list that was cut off), combine them.
- This is speech recognition in a room: a lone word or name with nothing around it is usually a misheard wake word
  or noise, not a statement. Never make a person, pet or fact out of it.
- Write each fact as one short standalone sentence. Use the user's name if the notes give it, otherwise "The user".
- If a new fact corrects or replaces an existing note, copy that note's text into "replaces", else use "".
- Categories: you (name, job, location, health), family (spouse, kids, pets, friends), preferences, home (rooms,
  devices), projects (things they are building or planning), other.
{explicit}Return {{"facts": []}} when there is nothing to save."""
EXPLICIT = ("- The user asked you to save this explicitly: save what they asked, even if it seems minor or "
            "temporary.\n")


def fragment(said):
    """The latest words are a fragment (under 3 words) that doesn't finish a sentence cut off just before ("a
    daughter named..." / "Lauren." is a real fact). Live 2026-12-06 on the room speaker: wake-word tails and misheard
    bits became family ("play classic rock. / Dhali" -> a dog named Dhali; "Status report. / Jervis." -> a son)."""
    last = said[-1].strip()
    if len(last.split()) >= 3:
        return False
    before = said[-2].strip() if len(said) > 1 else ""
    return not before.endswith(("...", "…"))


def words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS}


def overlap(a, b):
    """Share of the smaller word set found in the other."""
    wa, wb = words(a), words(b)
    return len(wa & wb) / min(len(wa), len(wb)) if wa and wb else 0.0


QUESTION_RE = re.compile(r"\W*(what|who|whom|whose|where|when|why|how|which|is|are|am|was|were|do|does|did|can|"
                         r"could|will|would|should|shall|may|might|have|has|tell me|remind me)\b", re.I)


def is_question(text):
    return text.strip().endswith("?") or bool(QUESTION_RE.match(text))


def explicit_request(text):
    """The "remember/forget ..." match, or None. "Can you remember my wife's name?" is a question, not a save."""
    m = EXPLICIT_RE.match(text)
    if m and text.strip().endswith("?") and " that " not in f" {text.lower()} ":
        return None
    return m


class Memory(Skill):
    name = "memory"
    prompt_changes = 2  # a new or changed note
    priority = 20

    def enabled(self):
        return self.ctx.settings.use_memory

    # ----- reading -----
    def facts(self):
        return self.ctx.db.query("SELECT * FROM facts WHERE deleted_at IS NULL ORDER BY created_at, rowid")

    def prompt(self):
        facts = self.facts()  # how to talk about notes ("was that saved?") is in instructions.md
        if not facts:
            return ""
        groups = []
        for cat in CATEGORIES:
            items = [f["text"] for f in facts if f["category"] == cat]
            if items:
                groups.append(CATEGORY_TITLES[cat] + ":\n" + "\n".join(f"- {t}" for t in items))
        return ("Notes about the user, saved from earlier conversations (use them when relevant; they are "
                 "the user's own words):\n" + "\n".join(groups))[:self.ctx.settings.memory_prompt_chars]

    # ----- changes (each is one transaction and one undoable change) -----
    def _change_id(self):
        row = self.ctx.db.one("SELECT COALESCE(MAX(change_id), 0) + 1 AS n FROM fact_events")
        return row["n"]

    def _event(self, change, fact_id, action, old=None, new=None, reason=""):
        self.ctx.db.run("INSERT INTO fact_events (change_id, fact_id, action, old_text, new_text, reason, at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", (change, fact_id, action, old, new, reason, now_text()))

    def _delete(self, change, f, action, reason=""):
        self.ctx.db.run("UPDATE facts SET deleted_at = ?, updated_at = ? WHERE id = ?", (now_text(), now_text(), f["id"]))
        self._event(change, f["id"], action, old=f["text"], reason=reason)

    def add(self, fact, category="other", source="heard", heard="", replaces=""):
        """Returns ('added'|'duplicate'|'empty', fact)."""
        fact = fact.strip().rstrip(".")
        if not fact:
            return "empty", fact
        db = self.ctx.db
        with db.transaction():
            facts = self.facts()
            wn = words(fact)  # a duplicate says nothing an existing note doesn't; extra detail is new
            if any(fact.lower() == f["text"].lower() or (wn and len(wn & words(f["text"])) / len(wn) >= 0.85)
                   for f in facts):
                return "duplicate", fact
            change = self._change_id()
            for f in facts:  # a cut-off sentence saved a partial note ("has a daughter"): fold it into the full one
                if f["heard"] and f["heard"] != heard and f["heard"] in heard and words(f["text"]) < wn:
                    self._delete(change, f, "fold", "completed by a later note")
            if replaces.strip():
                best = max(((overlap(replaces, f["text"]), f) for f in self.facts()), key=lambda s: s[0],
                           default=(0, None))
                if best[0] >= 0.6:
                    self._delete(change, best[1], "replace", f"replaced by: {fact}")
            fid = uuid.uuid4().hex[:8]
            db.run("INSERT INTO facts (id, text, category, source, heard, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (fid, fact, category if category in CATEGORIES else "other", source, heard[:300],
                    now_text(), now_text()))
            self._event(change, fid, "add", new=fact, reason=source)
            live = self.facts()
            for f in live[:max(0, len(live) - self.ctx.settings.memory_max)]:
                self._delete(change, f, "trim", "over the note limit")
        return "added", fact

    def forget(self, about):
        """Soft-deletes the notes that best match `about` (word overlap). Returns their texts."""
        db = self.ctx.db
        with db.transaction():
            facts, w = self.facts(), words(about)
            if not facts or not w:
                return []
            scored = [(len(w & words(f["text"])) / len(w), f) for f in facts]
            best = max(s for s, _ in scored)
            if best < 0.5:
                return []
            change = self._change_id()
            gone = [f for s, f in scored if s == best]
            for f in gone:
                self._delete(change, f, "forget", f"asked to forget: {about}")
            return [f["text"] for f in gone]

    def undo(self):
        """Reverts the most recent change that is not undone yet. Returns a description."""
        db = self.ctx.db
        with db.transaction():
            row = db.one("SELECT MAX(change_id) AS c FROM fact_events WHERE undone = 0")
            if not row or row["c"] is None:
                return "Nothing to undo."
            events = db.query("SELECT * FROM fact_events WHERE change_id = ? ORDER BY id DESC", (row["c"],))
            for e in events:
                if e["action"] in ("add", "import"):
                    db.run("UPDATE facts SET deleted_at = ?, updated_at = ? WHERE id = ?",
                           (now_text(), now_text(), e["fact_id"]))
                else:
                    db.run("UPDATE facts SET deleted_at = NULL, updated_at = ? WHERE id = ?", (now_text(), e["fact_id"]))
            db.run("UPDATE fact_events SET undone = 1 WHERE change_id = ?", (row["c"],))
            return "Undid: " + "; ".join(f"{e['action']} {e['new_text'] or e['old_text']!r}" for e in reversed(events))

    def history(self, limit=30):
        return self.ctx.db.query("SELECT * FROM fact_events ORDER BY id DESC LIMIT ?", (limit,))

    # ----- learning -----
    def extract(self, said, explicit=False):
        notes = "\n".join(f"- {f['text']}" for f in self.facts()) or "(none yet)"
        prompt = PROMPT.format(notes=notes, said="\n".join(f"- {s}" for s in said),
                               explicit=EXPLICIT if explicit else "")
        found = self.ctx.llm.json(prompt, SCHEMA).get("facts", [])
        return [f for f in found if isinstance(f, dict) and isinstance(f.get("fact"), str)]

    def learn(self, said, explicit=False):
        """Extract and save. Returns [(status, fact)]. If the extractor fails on an explicit request, the
        user's own words are saved as they are, so "remember this" always works."""
        heard = " / ".join(said)
        try:
            found = self.extract(said, explicit)
        except Exception as e:
            if not explicit:
                raise
            self.ctx.log(f"[memory extractor failed ({e}); saving your words as they are]")
            found = [{"fact": said[-1], "category": "other", "replaces": ""}]
        return [self.add(f["fact"], f.get("category", "other"), "told" if explicit else "heard", heard,
                         f.get("replaces", "")) for f in found]

    # ----- hooks -----
    def commands(self, turn):
        m = explicit_request(turn.text)
        if not m:
            return None
        if m.group(1).lower() == "forget":
            gone = self.forget(m.group(2))
            self.ctx.log(f"[{'Forgot: ' + '; '.join(gone) if gone else 'nothing matched'}]")
            return "Okay, I've forgotten that." if gone else "I couldn't find that in my notes."
        outcomes = self.learn(turn.conversation.user_texts()[-2:], explicit=True)
        saved = [f for st, f in outcomes if st == "added"]
        self.ctx.log(f"[{'Saved: ' + '; '.join(saved) if saved else 'nothing new'}]")
        return ("Got it, I'll remember that." if saved else
                "I already knew that." if outcomes else "I didn't find anything to save in that.")

    def after_turn(self, turn, reply):
        if reply.handled_by.startswith("command:"):
            return
        said = turn.conversation.user_texts()[-2:]
        if sum(len(x.split()) for x in said) < 3 or all(is_question(x) for x in said):
            return  # questions state no facts (the extractor once saved "has children" from "what are my kids' names?")
        if fragment(said):
            return
        for status, fact in self.learn(said):
            if status == "added":
                self.ctx.log(f"[learned: {fact}]")


SKILL = Memory
