"""Reminders ahead of an event ("remind me the day before my haircut on Friday at 2") and calendar dates
("December 10"). Written 2026-11-30 before the code. Fake clock; today is Saturday November 28, 10:00 AM.

Times are worked out in code and tested here exactly. The event's name comes from the model (2026-11-30, after
patterns misnamed it live); here a fake model says it (ctx.model_says), and the code's checks on it are tested.
The real model's naming is checked by tools/trap_test.py (cases E*)."""
import datetime as dt

import pytest

from voiceloop.skills.reminders import Reminders, named_in, parse_when

NOW = dt.datetime(2026, 11, 28, 10, 0)


def at(day, h, m=0):
    return dt.datetime(2026, 11, 28, h, m) + dt.timedelta(days=day)


@pytest.fixture
def rem(ctx):
    ctx.clock.t = NOW.timestamp()
    ctx.model_says = None
    ctx.prompts = []

    def model(prompt):
        ctx.prompts.append(prompt)
        if isinstance(ctx.model_says, Exception):
            raise ctx.model_says
        return {"what": ctx.model_says or ""}
    ctx.llm.json_reply = model
    return Reminders(ctx)


def due(rem):
    return [(dt.datetime.fromtimestamp(r["due_at"]), r["text"]) for r in rem.active()]


# ----- calendar dates -----
@pytest.mark.parametrize("text, want", [
    ("on December 10 at 3", at(12, 15)),
    ("Dec 10th at 3 pm", at(12, 15)),
    ("on december 10 at 9 am", at(12, 9)),
    ("on the 5th at 9 am", at(7, 9)),                 # the 5th: December 5
    ("on January 3", dt.datetime(2027, 1, 3, 9)),     # date only: 9 AM
    ("on November 2 at 3", dt.datetime(2027, 11, 2, 15)),  # already past this year: next year
    ("on November 28 at 4 pm", at(0, 16)),            # today, later
])
def test_calendar_dates(text, want):
    assert parse_when(text, NOW) == want


# ----- ahead of an event: the times -----
@pytest.mark.parametrize("text, want, what", [
    ("remind me the day before my haircut on Friday at 2", [at(5, 9)], "your haircut"),
    ("I have a haircut on Friday at 2, remind me an hour before", [at(6, 13)], "your haircut"),
    ("remind me 2 days before my dentist appointment on December 10 at 3 pm", [at(10, 9)],
     "your dentist appointment"),
    ("remind me the night before my flight on Friday at 7 am", [at(5, 19)], "your flight"),
    ("remind me 30 minutes before my call at 4 pm", [at(0, 15, 30)], "your call"),
    ("remind me the day before at 6 pm about my haircut on Friday at 2", [at(5, 18)], "your haircut"),
    ("remind me a week before mom's birthday on December 20", [at(15, 9)], "mom's birthday"),
    ("remind me the day before and an hour before my haircut on Friday at 2", [at(5, 9), at(6, 13)],
     "your haircut"),
    ("I've got a dentist appointment on December 10 at 3 pm, remind me 2 days before", [at(10, 9)],
     "your dentist appointment"),
    ("there's a meeting tomorrow at 2, remind me half an hour before", [at(1, 13, 30)], "the meeting"),
    ("remind me 2 hours before the game on Sunday at 1", [at(1, 11)], "the game"),
])
def test_ahead_of_an_event(rem, ctx, text, want, what):
    ctx.model_says = what
    rem.handle(text, source="chat")
    assert due(rem) == [(w, what) for w in want]
    assert all(r["event_at"] for r in rem.active())
    assert text in ctx.prompts[-1]  # the model saw exactly what was said


def test_founders_phrasings(rem, ctx):
    """Live 2026-11-30: the event in its own sentence, and speech-to-text hearing "and" as "in"."""
    ctx.model_says = "your haircut"
    assert rem.handle("i have a hair cut on dec 12 at 9:30AM. remind me the day before and one hour before.") == \
        "Okay, I'll remind you at 9 AM on Friday, December 11 and 8:30 AM on Saturday, December 12 " \
        "about your haircut at 9:30 AM on Saturday, December 12."
    rem.handle("cancel all reminders")
    rem.handle("I have a haircut on December 12 at 9:30 AM. Please remind me the day before in one hour before.")
    assert due(rem) == [(dt.datetime(2026, 12, 11, 9), "your haircut"),
                        (dt.datetime(2026, 12, 12, 8, 30), "your haircut")]


def test_reply_says_both_times(rem, ctx):
    ctx.model_says = "your haircut"
    assert rem.handle("remind me the day before my haircut on Friday at 2") == \
        "Okay, I'll remind you at 9 AM on Thursday about your haircut at 2 PM on Friday."
    ctx.model_says = "your dentist"
    assert rem.handle("remind me the day before and an hour before my dentist on Friday at 3") == \
        "Okay, I'll remind you at 9 AM on Thursday and 2 PM on Friday about your dentist at 3 PM on Friday."


def test_ring_says_when_the_event_is(rem, ctx):
    ctx.model_says = "your haircut"
    rem.handle("remind me the day before my haircut on Friday at 2", source="chat")
    ctx.clock.t = at(5, 9).timestamp()
    rem.tick()
    assert [(n.text, n.source) for n in ctx.notices] == [("Reminder: your haircut at 2 PM tomorrow.", "chat")]


def test_ring_an_hour_before(rem, ctx):
    ctx.model_says = "your call"
    rem.handle("remind me an hour before my call at 4 pm")
    ctx.clock.t = at(0, 15).timestamp()
    rem.tick()
    assert ctx.notices[0].text == "Reminder: your call at 4 PM today."


def test_rings_after_a_restart_late(rem, ctx):
    ctx.model_says = "your haircut"
    rem.handle("remind me the day before my haircut on Friday at 2", source="chat")
    fresh = Reminders(ctx)  # new process, same database; off until Thursday noon
    ctx.clock.t = at(5, 12).timestamp()
    fresh.tick()
    assert [n.text for n in ctx.notices] == ["While I wasn't running, you had a reminder: your haircut at 2 PM tomorrow."]


def test_already_past(rem, ctx):
    ctx.model_says = "your haircut"
    assert rem.handle("remind me the day before my haircut tomorrow at 2") == \
        "That time has already passed. Your haircut is at 2 PM tomorrow."
    assert rem.active() == []


def test_event_time_missing_asks_then_uses_the_answer(rem, ctx):
    ctx.model_says = "your haircut"
    assert rem.handle("remind me the day before my haircut", conv_id=1) == "When is your haircut?"
    assert rem.handle("Friday at 2", conv_id=1) == \
        "Okay, I'll remind you at 9 AM on Thursday about your haircut at 2 PM on Friday."


def test_pending_event_dropped_by_unrelated_answer(rem, ctx):
    ctx.model_says = "your haircut"
    rem.handle("remind me the day before my haircut", conv_id=1)
    assert rem.handle("what's the weather", conv_id=1) is None
    assert rem.handle("Friday at 2", conv_id=1) is None and rem.active() == []


def test_list_and_cancel(rem, ctx):
    ctx.model_says = "your haircut"
    rem.handle("remind me the day before and an hour before my haircut on Friday at 2")
    assert rem.handle("what reminders do I have") == \
        "You have your haircut at 2 PM on Friday (reminders at 9 AM on Thursday and 1 PM on Friday)."
    assert rem.handle("cancel the haircut reminder") == "Okay, cancelled all 2."


# ----- checks on the model's name for the event -----
def test_a_name_with_words_not_said_is_refused(rem, ctx):
    ctx.model_says = "your dentist appointment"  # made up: the user said haircut
    rem.handle("remind me the day before my haircut on Friday at 2")
    assert due(rem) == [(at(5, 9), "your event")]
    assert any("not what was said" in m for m in ctx.logs)


def test_model_down_still_sets_the_reminder(rem, ctx):
    ctx.model_says = ConnectionError("ollama is not running")
    assert rem.handle("remind me the day before my haircut on Friday at 2") == \
        "Okay, I'll remind you at 9 AM on Thursday about your event at 2 PM on Friday."


def test_empty_name_falls_back(rem, ctx):
    ctx.model_says = ""
    rem.handle("remind me an hour before my call at 4 pm")
    assert due(rem) == [(at(0, 15), "your event")]


@pytest.mark.parametrize("what, said, ok", [
    ("your haircut", "I have a hair cut on dec 12", True),      # hair cut / haircut
    ("your hair cut", "my haircut on Friday", True),
    ("mom's birthday", "a week before mom's birthday", True),
    ("your dentist appointment", "my haircut on Friday", False),
    ("the", "anything", False),                                  # no real word
    # Trap E4/E6 2026-11-30: the real model's good names were refused by a check that was too strict
    ("your dentist appointment", "dentist on the 15th at 3pm", True),          # generic word added
    ("your car's oil change", "I got the car in for an oil change", True),     # possessive
    ("your dentist appointment", "my haircut on the 15th", False),             # still refused: a different event
])
def test_named_in(what, said, ok):
    assert named_in(what, said) is ok


# ----- plain reminders: unchanged, no model -----
@pytest.mark.parametrize("text, want, what", [
    ("remind me at 3 to call the vet", at(0, 15), "call the vet"),
    ("remind me on December 10 at 3 to call the vet", at(12, 15), "call the vet"),
    ("remind me at 3 to stretch before dinner", at(0, 15), "stretch before dinner"),
])
def test_plain_reminders_still_work(rem, ctx, text, want, what):
    rem.handle(text)
    assert due(rem) == [(want, what)] and rem.active()[0]["event_at"] is None
    assert ctx.prompts == []  # the model isn't asked
