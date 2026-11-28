"""What a skill is given (Context) and what it can provide (Skill hooks, Tools, Notices).

A skill is one file in voiceloop/skills/ that defines `SKILL = <its class>`. Every hook is optional:

    commands(turn)        -> str | None  handle the request in code (fast, can't be skipped by the model)
    tools()               -> [Tool]      functions the language model may call
    prompt()              -> str         a section added to the system prompt
    before_llm(turn)                     runs before the model, e.g. search first for "latest ..." questions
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
    alarm: bool = False     # play an alarm sound first


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., Any]

    def spec(self):
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


@dataclass
class Context:
    settings: Any
    db: Any
    llm: Any
    clock: Callable[[], float]
    log: Callable[[str], None]
    notify: Callable[[Notice], None]
    skills: dict = field(default_factory=dict)  # name -> skill, filled in by the Assistant


class Skill:
    name = ""
    priority = 50           # commands are tried in priority order (lower first)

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

    def after_turn(self, turn, reply):
        pass

    def start(self):
        pass

    def on_wake(self, source):
        pass
