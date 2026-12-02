"""Timers skill: parsing, commands, the clock, persistence. Fake clock, in-file test database, no audio."""
import pytest

from voiceloop.skills.timers import Timers, parse_duration


@pytest.mark.parametrize("text,want", [
    ("10 minutes", 600), ("ten minutes", 600), ("an hour and a half", 5400), ("1 hour 30 minutes", 5400),
    ("ninety seconds", 90), ("twenty five minutes", 1500), ("half an hour", 1800), ("two and a half minutes", 150),
    ("a minute and a half", 90), ("a 5-minute timer", 300), ("2 hours", 7200), ("45 secs", 45), ("an hour", 3600),
    ("1 hour and 15 minutes", 4500), ("what's the weather", None), ("set a timer", None)])
def test_parse_duration(text, want):
    assert parse_duration(text) == want


@pytest.fixture
def tm(ctx):
    return Timers(ctx)


def test_not_timer_commands(tm):
    assert tm.handle("what's the weather today") is None
    assert tm.handle("how long is the Golden Gate Bridge") is None
    assert tm.handle("tell me about timers") is None


def test_set_list_cancel(tm, ctx):
    assert tm.handle("Set a timer for 10 minutes") == "Okay, 10 minute timer, starting now."
    r = tm.handle("Can you set a pasta timer for 8 minutes?")
    assert "pasta timer" in r and "8 minutes" in r and len(tm.active()) == 2
    assert tm.handle("Timer for 90 seconds").startswith("Okay, 1 minute 30 second timer")
    tm.handle("cancel all timers")
    assert tm.active() == []
    assert tm.handle("what timers do I have") == "You have no timers running."

    tm.handle("set a pasta timer for 8 minutes")
    tm.handle("set a timer for 20 minutes")
    ctx.clock.t += 125
    r = tm.handle("how much time is left on the pasta timer")
    assert "pasta timer with 5 minutes 55 seconds left" in r and "20 minute timer with 17 minutes left" in r
    r = tm.handle("cancel the pasta timer")
    assert "pasta" in r and len(tm.active()) == 1
    tm.handle("cancel the 20 minute timer")
    assert tm.active() == []

    tm.handle("set a timer for 5 minutes")
    tm.handle("set an egg timer for 7 minutes")
    r = tm.handle("cancel the timer")
    assert r.startswith("Which one?") and len(tm.active()) == 2


def test_saved_in_database(tm, ctx):
    tm.handle("set a pasta timer for 8 minutes", source="chat")
    again = Timers(ctx)  # e.g. after a restart
    assert [t["label"] for t in again.active()] == ["pasta"] and again.active()[0]["source"] == "chat"


def test_ringing(tm, ctx):
    tm.handle("set a pasta timer for 1 minute", source="headset")
    ctx.clock.t += 59
    tm.tick()
    assert ctx.notices == []
    ctx.clock.t += 2
    tm.tick()
    assert [(n.text, n.source, n.alarm) for n in ctx.notices] == [("Your pasta timer is done.", "headset", True)]
    assert tm.active() == []
    ctx.clock.t += 10
    tm.tick()
    assert len(ctx.notices) == 1                       # no repeat before 30 s
    ctx.clock.t += 25
    tm.tick()
    assert len(ctx.notices) == 2                       # repeats after 30 s
    for _ in range(2):
        ctx.clock.t += 31
        tm.tick()
    assert len(ctx.notices) == 3 and tm.ringing == []  # stops after 3 rings


def test_wake_word_silences(tm, ctx):
    tm.handle("set a timer for 1 minute")
    ctx.clock.t += 61
    tm.tick()
    tm.on_wake("headset")
    assert tm.silence() is False
    ctx.clock.t += 100
    tm.tick()
    assert len(ctx.notices) == 1


def test_fired_while_off_rings_late(tm, ctx):
    tm.handle("set a tea timer for 2 minutes")
    ctx.clock.t += 130  # due 10 s ago (a few seconds late counts as on time)
    Timers(ctx).tick()
    assert ctx.notices[0].text == "Your tea timer went off 10 seconds ago, while I wasn't running."


def test_cancel_while_ringing_silences(tm, ctx):
    tm.handle("set a timer for 1 minute")
    ctx.clock.t += 61
    tm.tick()
    assert tm.handle("stop the timer") == "Okay."
    assert tm.ringing == []


def test_too_long(tm):
    assert "24 hours" in tm.handle("set a timer for 30 hours")


def test_bare_stop_silences_a_ringing_timer_and_says_nothing(ctx):
    """2026-12-01: typed "stop" silenced the alarm, then went on to the model, which said "I can't stop timers"."""
    from types import SimpleNamespace
    t = Timers(ctx)
    t.ringer.add("x", lambda n, late: "Your timer is done.", "chat", rings=3, repeat_s=30, kind="timer")
    turn = SimpleNamespace(text="Stop.", source="chat", conversation=SimpleNamespace(id=1))
    assert t.commands(turn) == "" and t.ringer.ringing == []
    assert t.commands(turn) is None  # nothing rings now: a bare stop is not for the timers
