"""The assistant itself: text in, reply out. No audio, no devices.

Every front end (headset, typed chat, later a room device over WebSocket) does the same thing:
    assistant = Assistant(settings); assistant.start()
    conv = assistant.conversation("headset")
    reply = assistant.handle("what's the weather?", conv, on_sentence=speak, on_text=show, cancel=event)

handle() order: skill commands (code) -> skill before_llm hooks -> the model with skill tools, streamed
sentence by sentence -> after_turn hooks in the background. Every turn is logged in the database.
"""
import json
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field

from . import config as config_mod
from .base import Context, Notice, Said
from .db import DB, now_text
from .llm import LLM
from .skills import _route, load_skills
from .speech.spoken import NO_SPLIT

INSTRUCTIONS = os.path.join(os.path.dirname(__file__), "instructions.md")  # how the model should behave; plain text


def load_instructions(path=INSTRUCTIONS):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


SYSTEM = load_instructions()
MAX_TOOL_ROUNDS = 5
# Trap 2026-11-30: asked "up." while music played, the model wrote "Turning the music up." and called no tool. A
# check flags such a sentence; instead of only replacing it, the model gets one more round with this note.
RETRY = ("Your reply was going to say: {draft!r} But you called no tool, so nothing happened and that would be "
         "false. If one of your tools does it, call that tool now. Otherwise say briefly and plainly that you can't.")

# Questions worth a few seconds of thought: arithmetic with numbers, planning, comparing, explaining, advice.
# Everything else (chat, facts, commands, lookups) answers at once.
NUMBER = r"(\d|\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|hundred|" \
         r"half|quarter|dozen)\b)"
MATH = (r"how (many|much|long|far|old)|what time|(what|which) day|total|each|per|percent|split|divide|times|"
        r"costs?|left over|bigger|smaller|larger|greater|heavier|lighter|doubles?|twice|half")
REASON_RE = re.compile(
    rf"\b({MATH})\b(?=.*{NUMBER})|{NUMBER}(?=.*\b({MATH}|left)\b)|"
    r"\b(why|explain|compare|difference between|better|worse|pros and cons|should I|plan|planning|best way|"
    r"what if|figure out|calculate|work out|puzzle|riddle|trick question|step by step|recommend|which (one|is)|"
    r"how many times|how many letters)\b",
    re.I)
NOTES = ("Your private notes from thinking it over (may be unfinished; never read them out):\n{notes}\n\n"
         "Now answer the user directly and briefly.")


def needs_thought(text):
    return bool(REASON_RE.search(text))


@dataclass
class Reply:
    text: str = ""
    turn_id: int = 0
    handled_by: str = "llm"          # "llm" or "command:<skill>"
    first_word_s: float | None = None  # seconds from handle() to the first text
    first_word_at: float | None = None
    tools: list = field(default_factory=list)
    interrupted: bool = False
    llm_s: float | None = None   # time spent waiting on the model (all rounds, thinking included)
    tool_s: float | None = None  # time spent in tools
    rounds: int | None = None    # model calls this turn


class Conversation:
    """One back-and-forth session on one front end. History lives in memory; turns are logged in the db."""

    def __init__(self, assistant, source):
        self.assistant, self.source = assistant, source
        self.history = []
        self.id = assistant.db.run("INSERT INTO conversations (source, started_at) VALUES (?, ?)",
                                   (source, now_text()))

    def user_texts(self):
        return [m["content"] for m in self.history if m["role"] == "user"]

    def close(self):
        self.assistant.db.run("UPDATE conversations SET ended_at = ? WHERE id = ?", (now_text(), self.id))


class Turn:
    """What skills see while one request is handled."""

    def __init__(self, assistant, conversation, text, think, on_sentence, cancel):
        self.assistant, self.conversation, self.text, self.think = assistant, conversation, text, think
        self.on_sentence, self.cancel = on_sentence, cancel
        self.said_filler = False
        self.tools_used = []

    @property
    def source(self):
        return self.conversation.source

    def say(self, sentence):
        """Speak a sentence now (e.g. "Let me check.") ahead of the answer."""
        self.said_filler = True
        if self.on_sentence:
            self.on_sentence(sentence)

    def add_tool_result(self, name, args, result):
        h = self.conversation.history
        h.append({"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]})
        h.append({"role": "tool", "tool_name": name, "content": str(result)})
        self.tools_used.append(name)


class SentenceSplitter:
    """Feeds streamed text, returns pieces ready to speak, so speech starts before the answer is complete.
    The first piece may be a clause ("The weather in Portland today is cloudy,") so the voice starts sooner;
    after that, whole sentences (they sound more natural). A sentence ends at . ! ? followed by a space, so
    "3.5" is never cut at "3."."""

    def __init__(self, first_clause_words=4):
        self.buf = ""
        self.first_clause_words = first_clause_words  # 0 = whole sentences only
        self.started = False

    def feed(self, piece):
        self.buf += piece
        out = []
        while True:
            m = next((m for m in re.finditer(r"[.!?]\s+", self.buf) if self._ends_sentence(m)), None)
            if m:
                out.append(self.buf[:m.start() + 1].strip())
                self.buf = self.buf[m.end():]
                continue
            if not self.started and not out and self.first_clause_words:
                # The first clause long enough to be worth saying alone. "Yes," is too short, so the piece runs on to
                # the next break: "Yes, dogs can eat tuna in moderation," instead of waiting for the whole sentence
                # (live 2026-12-07: a 27-word first sentence, 5.8 s to the first word).
                for c in re.finditer(r"(?:[,;:]|\s[-\u2014])(?=\s)", self.buf):
                    head = self.buf[:c.end()]
                    if len(head.split()) >= self.first_clause_words:
                        out.append(head.strip())
                        self.buf = self.buf[c.end():].lstrip()
                        break
            break
        self.started = self.started or bool(out)
        return out

    def _ends_sentence(self, m):
        """'. ' ends a sentence unless it's too short, follows an abbreviation ("Nov. 30", "Dr. Smith", "e.g.
        apples"), or the next word starts lowercase or with a digit ("7 a.m. tomorrow", "approx. 5")."""
        head, rest = self.buf[:m.start() + 1], self.buf[m.end():]
        if len(head.strip()) <= 3 or NO_SPLIT.search(head):
            return False
        if not rest:  # nothing after it yet: a plain sentence goes now (speed); "7 a.m. " waits for the next word
            return not re.search(r"\b[ap]\.\s?m\.$", head, re.I)
        return not (rest[0].islower() or rest[0].isdigit())

    def flush(self):
        rest, self.buf = self.buf.strip(), ""
        return [rest] if rest else []


def fit_history(history, max_chars, max_turns):
    """Messages to send, kept inside the context window. Web results are large (~6k chars each), so older
    turns keep their questions and answers but lose their raw results; then the oldest turns are dropped."""
    def size(msgs):
        return sum(len(m.get("content") or "") + 50 for m in msgs)

    last_user = max(i for i, m in enumerate(history) if m["role"] == "user")
    older, current = history[:last_user], list(history[last_user:])
    older = [{**m, "content": "(earlier web results omitted)"} if m["role"] == "tool" else m for m in older]
    tool_idx = [i for i, m in enumerate(current) if m["role"] == "tool"]
    for i in tool_idx[:-1]:  # several lookups this turn: keep the newest in full, shorten the rest
        current[i] = {**current[i], "content": current[i]["content"][:1500]}
    turns_seen = sum(m["role"] == "user" for m in older)
    while older and (size(older) + size(current) > max_chars or turns_seen >= max_turns):
        nxt = next((i for i, m in enumerate(older) if i > 0 and m["role"] == "user"), len(older))
        older, turns_seen = older[nxt:], turns_seen - 1  # drop the oldest whole turn
    return older + current


class Assistant:
    def __init__(self, settings=None, db=None, llm=None, clock=time.time, log=print, skills=None):
        self.settings = settings or config_mod.load()
        if db is None:
            from .importer import import_legacy
            db = DB(self.settings.db_path)
            import_legacy(db, log=log)  # old memory.json / timers.json / turns.csv, once
        self.db = db
        self._events, self._events_lock, self._events_thread = queue.Queue(maxsize=1000), threading.Lock(), None
        self.llm = llm or LLM(self.settings.model, self.settings.ollama_url, self.settings.num_ctx)
        self.log = log
        self._notifiers = {}  # source -> function(Notice)
        self._players = {}    # source -> music player (front ends that can play music)
        self.ctx = Context(self.settings, self.db, self.llm, clock, self._log, self.notify,
                           player=self._players.get)
        self.skills = skills if skills is not None else load_skills(self.ctx)
        self.ctx.skills = {s.name: s for s in self.skills}

    def _log(self, msg):
        self.log(msg)

    # ----- life cycle -----
    def start(self, warm=True):
        """Load the model and start skills' background work (e.g. the timer clock)."""
        if warm:
            self.warm()
        for s in self.skills:
            s.start()

    def warm(self):
        """One one-token request with the prompt and tools a real question sends now: keeps the model's memory in
        use and its processed prompt start fresh. Nothing is saved or said."""
        specs = [t.spec() for t in self.tools().values()] if self.settings.use_tools else []
        self.llm.warm(self.system_prompt(), specs)
        _route.warm(self.llm)  # the per-turn router's fixed opening, so its prompt read is short too

    def conversation(self, source):
        return Conversation(self, source)

    # ----- notices (things the assistant says unprompted) -----
    def add_notifier(self, source, fn):
        """A front end registers how it delivers notices (speak, print, send to a device)."""
        self._notifiers[source] = fn

    def add_player(self, source, player):
        """A front end that can play music (radio skill) registers its player: play(url, name), stop(), playing,
        now, volume(delta)."""
        self._players[source] = player

    def remove_player(self, source, player):
        """A front end's connection ended. Only if `player` is still the one registered (a reconnect may have replaced it)."""
        if self._players.get(source) is player:
            del self._players[source]

    def notify(self, notice: Notice):
        targets = [self._notifiers[notice.source]] if notice.source in self._notifiers else \
            list(self._notifiers.values())
        if not targets:
            self.log(f"[notice: {notice.text}]")
        for fn in targets:
            try:
                fn(notice)
            except Exception as e:
                self.log(f"[could not deliver a notice: {e}]")

    def on_wake(self, source):
        for s in self.skills:
            s.on_wake(source)

    # ----- the prompt -----
    def system_prompt(self):
        """Fixed text first, things that change last: Ollama reuses its work on an unchanged start of the prompt,
        so the clock (changes every minute) goes at the very end."""
        home = (f" The user lives in {self.settings.home_city}; use it when they don't name a place."
                if self.settings.home_city else "")
        ordered = sorted(self.skills, key=lambda s: s.prompt_changes)  # stable: same order within a level
        parts = [SYSTEM + home] + [p for p in (s.prompt() for s in ordered) if p]
        parts.append(f"Right now it is {time.strftime('%A, %B %-d, %Y')}, {time.strftime('%-I:%M %p')}.")
        return "\n\n".join(parts)

    def tools(self):
        return {t.name: t for s in self.skills for t in s.tools()}

    # ----- one request -----
    def handle(self, text, conversation, think=False, on_sentence=None, on_text=None, cancel=None) -> Reply:
        t0 = time.time()
        conversation.history.append({"role": "user", "content": text})
        turn = Turn(self, conversation, text, think, on_sentence, cancel)
        reply = Reply()

        def done_in_code(answer, skill):
            reply.text, reply.handled_by = answer, f"command:{skill.name}"
            reply.first_word_at, reply.first_word_s = time.time(), time.time() - t0
            if on_text:
                on_text(answer)
            if on_sentence:
                on_sentence(answer)
            conversation.history.append({"role": "assistant", "content": answer})
            return self._finish(turn, reply)

        for s in sorted(self.skills, key=lambda s: s.priority):
            answer = s.commands(turn)
            if answer is not None:
                return done_in_code(answer, s)

        if think:
            turn.say("Let me think about that.")
        for s in self.skills:
            answer = s.before_llm(turn)
            if answer is not None:  # the per-turn router found a request this skill carries out in code
                return done_in_code(answer, s)
        if (not think and self.settings.think_budget_s > 0 and not turn.tools_used and needs_thought(text)):
            turn.think = "budget"  # a few seconds of thought, then answer with what it worked out
            reply.handled_by = "llm+think"
            turn.say("Let me think.")
        reply = self._ask_model(turn, reply, t0, on_text)
        return self._finish(turn, reply)

    def _ask_model(self, turn, reply, t0, on_text):
        conv, split = turn.conversation, SentenceSplitter(self.settings.first_clause_words)

        correction = []  # a skill's check replaced a sentence: say that instead, drop the rest of this answer
        # A sentence a check flags is held (with everything after it) until the model's answer for this round is
        # complete and its tools have run: "Playing Dance FM." followed by the radio_play call in the same answer
        # is true once the tool has run (trap 2026-11-30: it was replaced before the tool ran).
        held, why = [], []

        def flagged(sentence):
            for s in self.skills:
                fixed = s.check(turn, sentence)
                if fixed:
                    return s, fixed
            return None

        def out(sentence):
            if turn.on_sentence:
                turn.on_sentence(sentence)

        def speak(sentence):
            if correction:
                return
            if held or flagged(sentence):
                held.append(sentence)
                return
            out(sentence)

        def settle(retry=False):
            """Say the held sentences that are now fine. The first one still flagged is replaced by the check's
            correction, or, with retry, dropped (with the rest) and returned so the model can try again."""
            pending = held[:]
            held.clear()
            for sentence in pending:
                if correction:
                    return None
                f = flagged(sentence)
                if f and retry:
                    self.log(f"[{f[0].name}: held {sentence!r}; asking the model to use its tool]")
                    why[:] = [getattr(f[0], "retry_note", RETRY)]
                    return sentence
                if f:
                    s, fixed = f
                    correction.append(fixed)
                    self.log(f"[{s.name}: replaced {sentence!r}]")
                    if on_text:
                        on_text(f"\n[corrected] {fixed}")
                    out(fixed)
                    return None
                out(sentence)
            return None

        def emit(piece):
            if reply.first_word_at is None:
                reply.first_word_at = time.time()
                reply.first_word_s = reply.first_word_at - t0
            if on_text and not correction:
                on_text(piece)
            for sentence in split.feed(piece):
                speak(sentence)

        tools, specs = {}, []  # refreshed every round: a tool that failed this turn (search down) is withdrawn

        def run(messages, think, deadline=None):
            """Stream one model answer. Returns (text, tool calls, thinking, interrupted).
            With a deadline, thinking that runs past it is cut off (the text is then empty)."""
            full, calls, notes = "", [], ""
            stream = self.llm.stream(messages, specs, think)
            reply.rounds = (reply.rounds or 0) + 1
            began = time.time()
            try:
                return consume(stream, deadline, full, calls, notes)
            finally:
                reply.llm_s = (reply.llm_s or 0.0) + time.time() - began

        def consume(stream, deadline, full, calls, notes):
            for kind, value in stream:
                if turn.cancel is not None and turn.cancel.is_set():
                    stream.close()
                    return full, calls, notes, True
                if kind == "thinking":
                    notes += value
                    if deadline and time.time() > deadline:
                        stream.close()  # Ollama stops generating when the connection closes
                        break
                elif kind == "text":
                    full += value
                    emit(value)
                elif kind == "tool_calls":
                    calls += value
            return full, calls, notes, False

        retry_note, retried = None, False
        for _ in range(MAX_TOOL_ROUNDS):
            tools = self.tools() if self.settings.use_tools else {}
            specs[:] = [t.spec() for t in tools.values()]
            messages = [{"role": "system", "content": self.system_prompt()}] + fit_history(
                conv.history, self.settings.history_chars, self.settings.max_turns)
            if retry_note:
                messages.append({"role": "system", "content": retry_note})
                retry_note = None
            if turn.think == "budget":  # think for a few seconds, then answer from the notes if not done
                turn.think = False       # only once; a later round (after a tool) answers at once
                started = time.time()
                full, calls, notes, stopped = run(messages, True, started + self.settings.think_budget_s)
                cut = not (full or calls or stopped)
                self.log(f"[thought {time.time() - started:.1f}s, {len(notes)} chars{', cut off' if cut else ''}]")
                if cut:
                    messages.append({"role": "system", "content": NOTES.format(notes=notes.strip())})
                    full, calls, _, stopped = run(messages, False)
            else:
                full, calls, _, stopped = run(messages, bool(turn.think))
            if stopped:  # interrupted: keep what was said
                conv.history.append({"role": "assistant", "content": full + " [interrupted by the user]"})
                reply.text, reply.interrupted = full, True
                return reply
            if not calls:
                for sentence in split.flush():
                    speak(sentence)
                draft = settle(retry=not retried and bool(specs))
                if draft:  # it said it did something but called no tool: one more try, with the tools
                    retried, retry_note = True, (why[0] if why else RETRY).format(draft=draft)
                    if on_text:
                        on_text(" [retrying]\n")
                    continue
                text = correction[0] if correction else full
                conv.history.append({"role": "assistant", "content": text})
                reply.text = text
                break
            conv.history.append({"role": "assistant", "content": full, "tool_calls": calls})
            if not turn.said_filler and any(getattr(tools.get(c["function"]["name"]), "filler", True) for c in calls):
                turn.say("Let me check.")
            finals = []  # tool results that are the answer (base.Said)
            for call in calls:
                name, args = call["function"]["name"], call["function"].get("arguments") or {}
                started = time.time()
                try:
                    result = tools[name].fn(**args) if name in tools else f"Unknown tool {name}."
                except Exception as e:
                    result = f"{name} failed: {e}"
                    self.event("tool_error", None, f"{name}: {type(e).__name__}: {e}"[:300], conv.source)
                reply.tool_s = (reply.tool_s or 0.0) + time.time() - started
                self.log(f"[{name}: {json.dumps(args)}] ({time.time() - started:.1f}s)")
                conv.history.append({"role": "tool", "tool_name": name, "content": str(result)})
                turn.tools_used.append(name)
                if isinstance(result, Said):
                    finals.append(str(result))
            if finals:
                # The code's own report is the reply; the model's words about it are dropped (live 2026-11-30: it
                # said "Playing <a made-up station>", and a check comparing its wording with the truth misfired).
                held.clear()
                split.flush()
                text = " ".join(finals)
                if reply.first_word_at is None:
                    reply.first_word_at = time.time()
                    reply.first_word_s = reply.first_word_at - t0
                if on_text:
                    on_text(("\n" if full.strip() else "") + text)
                for sentence in finals:
                    out(sentence)
                conv.history.append({"role": "assistant", "content": text})
                reply.text = text
                return reply
            settle()  # sentences held this round are judged now that its tools have run
        for sentence in split.flush():
            speak(sentence)
        settle()
        return reply

    def _finish(self, turn, reply):
        reply.tools = list(turn.tools_used)
        reply.turn_id = self.db.run(
            "INSERT INTO turns (conversation_id, at, model, heard, reply, handled_by, tools, first_word_s, "
            "llm_s, tool_s, rounds) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (turn.conversation.id, now_text(), self.settings.model, turn.text, reply.text, reply.handled_by,
             ",".join(reply.tools), reply.first_word_s, reply.llm_s, reply.tool_s, reply.rounds))
        for s in self.skills:  # background: learning facts must never delay the answer
            threading.Thread(target=self._after, args=(s, turn, reply), daemon=True).start()
        return reply

    def _after(self, skill, turn, reply):
        try:
            skill.after_turn(turn, reply)
        except Exception as e:
            self.log(f"[{skill.name}: {e}]")

    def record(self, reply, **metrics):
        """Front ends add what only they know (wake score, speech-to-text time, time to first audio)."""
        allowed = {"wake_score", "stt_s", "to_audio_s", "interrupted_by", "level", "noise", "confidence", "voiced_s"}
        cols = {k: v for k, v in metrics.items() if k in allowed and v is not None}
        if cols and reply.turn_id:
            self.db.run(f"UPDATE turns SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?",
                        (*cols.values(), reply.turn_id))

    def event(self, kind, value=None, detail="", source=""):
        """Note something that is not a turn (a wake with no speech, an error). Never blocks and never raises:
        the write happens on a background thread, and a failed write is dropped."""
        try:
            self._events.put_nowait((now_text(), source, kind, value, str(detail)))
        except Exception:
            return
        with self._events_lock:
            if self._events_thread is None:
                self._events_thread = threading.Thread(target=self._write_events, daemon=True)
                self._events_thread.start()

    def _write_events(self):
        while True:
            row = self._events.get()
            try:
                if row is not None:
                    self.db.run("INSERT INTO events (at, source, kind, value, detail) VALUES (?, ?, ?, ?, ?)", row)
            except Exception:
                pass  # logging must never hurt a turn
            finally:
                self._events.task_done()

    def flush_events(self, timeout=5.0):
        """Wait for queued events to be written (tests, shutdown)."""
        end = time.time() + timeout
        while self._events.unfinished_tasks and time.time() < end:
            time.sleep(0.01)

    def log_missed_wake(self, source, wake_score):
        """The wake word fired but nobody spoke: logged so false wakes can be counted."""
        self.db.run("INSERT INTO turns (at, model, heard, handled_by, wake_score) VALUES (?, ?, '', ?, ?)",
                    (now_text(), self.settings.model, f"no speech:{source}", wake_score))
