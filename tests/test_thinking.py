"""Thinking budget: reasoning questions think for a few seconds, then answer from the notes; others answer at once."""
import time

from voiceloop.core import Assistant, needs_thought
from voiceloop.db import DB


def test_which_questions_get_thought():
    for q in ["A bat and a ball cost $1.10 and the bat costs a dollar more. How much is the ball?",
              "If I leave at 2:45 and the drive is 100 minutes, what time do I get there?",
              "Why do my tires lose air in the winter?", "Should I fix the old bike or buy a new one?",
              "What's the best way to plan a three day trip to Chicago?", "Compare a heat pump and a furnace."]:
        assert needs_thought(q), q
    for q in ["What's the capital of Australia?", "Tell me a joke.", "Who wrote Hamlet?", "Good morning.",
              "How tall is Mount Everest?", "Set a timer for ten minutes."]:
        assert not needs_thought(q), q


class SlowThinker:
    """Thinks for `think_s` (in small pieces), then answers. After a cut-off it answers from the notes."""

    def __init__(self, think_s):
        self.think_s, self.calls = think_s, []

    def stream(self, messages, tools=(), think=False):
        self.calls.append((messages, think))
        if think:
            end = time.time() + self.think_s
            while time.time() < end:
                time.sleep(0.01)
                yield "thinking", "hmm "
            yield "text", "Finished thinking. "
        else:
            yield "text", "From my notes. " if "private notes" in messages[-1]["content"] else "Quick answer. "

    def warm(self, system=None):
        pass


def make(settings, think_s, budget):
    settings.think_budget_s = budget
    llm = SlowThinker(think_s)
    return Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None, skills=[]), llm


def test_long_thinking_is_cut_off_and_answered_from_notes(settings):
    a, llm = make(settings, think_s=5, budget=0.2)
    said = []
    t0 = time.time()
    r = a.handle("Why is the sky blue?", a.conversation("chat"), on_sentence=said.append)
    assert time.time() - t0 < 1.5                     # did not wait for the 5 s of thinking
    assert said == ["Let me think.", "From my notes."] and r.handled_by == "llm+think"
    assert [think for _, think in llm.calls] == [True, False]
    assert "hmm" in llm.calls[1][0][-1]["content"]    # the notes were handed over
    assert "private notes" not in str(a.conversation("chat").history)


def test_short_thinking_answers_directly(settings):
    a, llm = make(settings, think_s=0.05, budget=2)
    r = a.handle("Why is the sky blue?", a.conversation("chat"))
    assert r.text.strip() == "Finished thinking." and len(llm.calls) == 1


def test_plain_questions_and_budget_off_answer_at_once(settings):
    a, llm = make(settings, think_s=5, budget=2)
    assert a.handle("Who wrote Hamlet?", a.conversation("chat")).text.strip() == "Quick answer."
    a, llm = make(settings, think_s=5, budget=0)
    r = a.handle("Why is the sky blue?", a.conversation("chat"))
    assert r.text.strip() == "Quick answer." and r.handled_by == "llm"
