"""What a skill is given (Context) and what it can provide (Skill hooks, Tools, Notices).

A skill is one file in voiceloop/skills/ that defines `SKILL = <its class>`. Every hook is optional:

    commands(turn)        -> str | None  handle the request in code (fast, can't be skipped by the model)
    tools()               -> [Tool]      functions the language model may call
    prompt()              -> str         a section added to the system prompt
    before_llm(turn)      -> str | None  runs before the model, e.g. search first for "latest ..." questions; a
                                         reply here ends the turn without the model (an action the router found)
    check(turn, sentence) -> str | None  each sentence the model writes, before it is spoken: return a
                                         correction to say instead (the rest of that answer is dropped)
    after_turn(turn, reply)              runs in the background after the reply, e.g. learn facts
    start()                              start background work, e.g. the timer clock
    on_wake(source)                      the user said the wake word on `source` (e.g. silence a timer)

Skills never touch audio. To speak or show something unprompted (a timer going off), call
ctx.notify(Notice(...)); each front end delivers it its own way (headset speaks it, chat prints it).
"""
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Notice:
    text: str
    source: str = ""        # the front end that should deliver it ("" = all)
    alarm: bool = False     # play the alarm sound (chime.py) first
    ring: int = 1           # which ring of an alarm this is; only the first one says the words


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., Any]
    filler: bool = True     # say "Let me check." while it runs (not for instant ones like the radio)

    def spec(self):
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


class Said(str):
    """A tool result that is the reply, said as is: the model says nothing more that turn. For tools that act
    (the radio): what was done is reported by the code that did it, never re-worded by the model."""


@dataclass
class Context:
    settings: Any
    db: Any
    llm: Any
    clock: Callable[[], float]
    log: Callable[[str], None]
    notify: Callable[[Notice], None]
    skills: dict = field(default_factory=dict)  # name -> skill, filled in by the Assistant
    player: Callable[[str], Any] = lambda source: None  # source -> that front end's music player, or None


class Skill:
    name = ""
    priority = 50           # commands are tried in priority order (lower first)
    # How often prompt() changes: 0 rarely (fixed text), higher = more often. Sections are placed in this order, so
    # a change re-processes only what follows it: Ollama reuses an unchanged prompt start, and a change near the top
    # re-reads the whole ~4,500-token prompt (4.6 s instead of 0.55 s, measured 2026-12-07).
    prompt_changes = 0

    def __init__(self, ctx: Context):
        self.ctx = ctx

    def enabled(self):
        return True

    def commands(self, turn):
        return None

    def tools(self):
        return []

    def prompt(self):
        return ""

    def before_llm(self, turn):
        pass

    def check(self, turn, sentence):
        return None

    def after_turn(self, turn, reply):
        pass

    def start(self):
        pass

    def on_wake(self, source):
        pass
