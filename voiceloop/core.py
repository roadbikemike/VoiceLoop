"""The assistant itself: text in, reply out. No audio, no devices.

Every front end (headset, typed chat, later a room device over WebSocket) does the same thing:
    assistant = Assistant(settings); assistant.start()
    conv = assistant.conversation("headset")
    reply = assistant.handle("what's the weather?", conv, on_sentence=speak, on_text=show, cancel=event)

handle() order: skill commands (code) -> skill before_llm hooks -> the model with skill tools, streamed
sentence by sentence -> after_turn hooks in the background. Every turn is logged in the database.
"""
import json
import re
import threading
import time
from dataclasses import dataclass, field

from . import config as config_mod
from .base import Context, Notice
from .db import DB, now_text
from .llm import LLM
from .skills import load_skills

SYSTEM = ("You are a helpful voice assistant. Answer briefly and plainly, in one to three sentences. "
          "Your answers are spoken aloud, so no markdown, lists, URLs or symbols. "
          "You can't follow up later on your own, so never promise to (\"I'll let you know\").")
MAX_TOOL_ROUNDS = 5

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
            m = re.search(r"^(.*?[.!?])\s+(.*)$", self.buf, re.S)
            if m and len(m.group(1)) > 3:
                out.append(m.group(1).strip())
                self.buf = m.group(2)
                continue
            if not self.started and not out and self.first_clause_words:
                c = re.search(r"^(.*?(?:[,;:]|\s[-\u2014]))\s+(.*)$", self.buf, re.S)
                if c and len(c.group(1).split()) >= self.first_clause_words:
                    out.append(c.group(1).strip())
                    self.buf = c.group(2)
            break
        self.started = self.started or bool(out)
        return out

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
        self.llm = llm or LLM(self.settings.model, self.settings.ollama_url, self.settings.num_ctx)
        self.log = log
        self._notifiers = {}  # source -> function(Notice)
        self.ctx = Context(self.settings, self.db, self.llm, clock, self._log, self.notify)
        self.skills = skills if skills is not None else load_skills(self.ctx)
        self.ctx.skills = {s.name: s for s in self.skills}

    def _log(self, msg):
        self.log(msg)

    # ----- life cycle -----
    def start(self, warm=True):
        """Load the model and start skills' background work (e.g. the timer clock)."""
        if warm:
            self.llm.warm(self.system_prompt())
        for s in self.skills:
            s.start()

    def conversation(self, source):
        return Conversation(self, source)

    # ----- notices (things the assistant says unprompted) -----
    def add_notifier(self, source, fn):
        """A front end registers how it delivers notices (speak, print, send to a device)."""
        self._notifiers[source] = fn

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
        parts = [SYSTEM + home] + [p for p in (s.prompt() for s in self.skills) if p]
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

        for s in sorted(self.skills, key=lambda s: s.priority):
            answer = s.commands(turn)
            if answer is not None:
                reply.text, reply.handled_by = answer, f"command:{s.name}"
                reply.first_word_at, reply.first_word_s = time.time(), time.time() - t0
                if on_text:
                    on_text(answer)
                if on_sentence:
                    on_sentence(answer)
                conversation.history.append({"role": "assistant", "content": answer})
                return self._finish(turn, reply)

        if think:
            turn.say("Let me think about that.")
        for s in self.skills:
            s.before_llm(turn)
        if (not think and self.settings.think_budget_s > 0 and not turn.tools_used and needs_thought(text)):
            turn.think = "budget"  # a few seconds of thought, then answer with what it worked out
            reply.handled_by = "llm+think"
            turn.say("Let me think.")
        reply = self._ask_model(turn, reply, t0, on_text)
        return self._finish(turn, reply)

    def _ask_model(self, turn, reply, t0, on_text):
        conv, split = turn.conversation, SentenceSplitter(self.settings.first_clause_words)

        def emit(piece):
            if reply.first_word_at is None:
                reply.first_word_at = time.time()
                reply.first_word_s = reply.first_word_at - t0
            if on_text:
                on_text(piece)
            for sentence in split.feed(piece):
                if turn.on_sentence:
                    turn.on_sentence(sentence)

        tools = self.tools() if self.settings.use_tools else {}
        specs = [t.spec() for t in tools.values()]

        def run(messages, think, deadline=None):
            """Stream one model answer. Returns (text, tool calls, thinking, interrupted).
            With a deadline, thinking that runs past it is cut off (the text is then empty)."""
            full, calls, notes = "", [], ""
            stream = self.llm.stream(messages, specs, think)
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

        for _ in range(MAX_TOOL_ROUNDS):
            messages = [{"role": "system", "content": self.system_prompt()}] + fit_history(
                conv.history, self.settings.history_chars, self.settings.max_turns)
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
                conv.history.append({"role": "assistant", "content": full})
                reply.text = full
                break
            conv.history.append({"role": "assistant", "content": full, "tool_calls": calls})
            if not turn.said_filler:
                turn.say("Let me check.")
            for call in calls:
                name, args = call["function"]["name"], call["function"].get("arguments") or {}
                started = time.time()
                try:
                    result = tools[name].fn(**args) if name in tools else f"Unknown tool {name}."
                except Exception as e:
                    result = f"{name} failed: {e}"
                self.log(f"[{name}: {json.dumps(args)}] ({time.time() - started:.1f}s)")
                conv.history.append({"role": "tool", "tool_name": name, "content": str(result)})
                turn.tools_used.append(name)
        for sentence in split.flush():
            if turn.on_sentence:
                turn.on_sentence(sentence)
        return reply

    def _finish(self, turn, reply):
        reply.tools = list(turn.tools_used)
        reply.turn_id = self.db.run(
            "INSERT INTO turns (conversation_id, at, model, heard, reply, handled_by, tools, first_word_s) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (turn.conversation.id, now_text(), self.settings.model, turn.text, reply.text, reply.handled_by,
             ",".join(reply.tools), reply.first_word_s))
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
        allowed = {"wake_score", "stt_s", "to_audio_s", "interrupted_by"}
        cols = {k: v for k, v in metrics.items() if k in allowed and v is not None}
        if cols and reply.turn_id:
            self.db.run(f"UPDATE turns SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?",
                        (*cols.values(), reply.turn_id))

    def log_missed_wake(self, source, wake_score):
        """The wake word fired but nobody spoke: logged so false wakes can be counted."""
        self.db.run("INSERT INTO turns (at, model, heard, handled_by, wake_score) VALUES (?, ?, '', ?, ?)",
                    (now_text(), self.settings.model, f"no speech:{source}", wake_score))
