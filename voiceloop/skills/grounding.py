"""A figure with a unit (miles per hour, degrees, percent, dollars) must come from this conversation.

2026-12-02: asked "Which direction?" after a weather answer, the model said "west at 15 mph" with no lookup and no
such number anywhere. It then contradicted itself and apologised. A sentence stating such a figure that appears
nowhere in the conversation (the user's words, tool results) is held; the model gets one try to use a tool or say it
doesn't know, and if it still states the figure the sentence is replaced. It matches numbers, not wording.
Only checked once a tool has answered in this conversation, so plain general knowledge ("water boils at 212 degrees
Fahrenheit") is never touched."""
import re

from ..base import Skill

# a number, then a unit that is a measurement from the world (not arithmetic or counting)
FIGURE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:mph|miles per hour|km/h|%|percent|°|degrees (?:fahrenheit|celsius)|"
                    r"inches of mercury|inches|dollars)|\$\s?(\d[\d,]*(?:\.\d+)?)", re.I)
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
LOOKBACK = 12  # messages


def numbers(text):
    out = []
    for m in NUMBER.findall(text):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


class Grounding(Skill):
    name = "grounding"
    priority = 90
    retry_note = ("Your reply was going to say: {draft!r} But that figure is not in your data and you called no tool. "
                  "If a tool can give it, call that tool now. Otherwise say briefly that you don't have it. "
                  "Never guess a number.")

    def check(self, turn, sentence):
        history = turn.conversation.history[-LOOKBACK:]
        if not any(m.get("role") == "tool" for m in history) or "web_search" in turn.tools_used:
            return None  # nothing was looked up recently: not this check's business
        known = [n for m in history for n in numbers(str(m.get("content", "")))]
        for m in FIGURE.finditer(sentence):
            n = float((m.group(1) or m.group(2)).replace(",", ""))
            if not any(abs(n - k) < 1 for k in known):
                return "I don't have that figure."
        return None


SKILL = Grounding
