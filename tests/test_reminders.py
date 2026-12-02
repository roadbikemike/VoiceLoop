"""Reminders and alarms: time parsing, commands, ringing, persistence. Fake clock, no audio."""
import datetime as dt

import pytest

from voiceloop.skills.reminders import Reminders, parse_when, what_to_remind

NOW = dt.datetime(2026, 11, 28, 10, 0)  # Saturday 10:00 AM


def at(day, h, m=0):
    return dt.datetime(2026, 11, 28, h, m) + dt.timedelta(days=day)


@pytest.mark.parametrize("text,alarm,want", [
    ("remind me at 3 to call the vet", False, at(0, 15)),             # next 3 o'clock: 3 PM today
    ("remind me at 9 to stretch", False, at(0, 21)),                  # 9 AM has passed: 9 PM
    ("remind me at 3 am to check the dough", False, at(1, 3)),
    ("remind me to call the vet at 3:30 p.m.", False, at(0, 15, 30)),
    ("remind me at 15:45 to leave", False, at(0, 15, 45)),
    ("remind me in 20 minutes to check the oven", False, NOW + dt.timedelta(minutes=20)),
    ("remind me in an hour and a half to move the car", False, NOW + dt.timedelta(minutes=90)),
    ("remind me in 1 hour and 30 minutes to stretch", False, NOW + dt.timedelta(minutes=90)),
    ("remind me tomorrow at 9 to take out the trash", False, at(1, 9)),
    ("remind me tomorrow at 3 to call mom", False, at(1, 15)),        # with a day: 1-6 = afternoon
    ("remind me tomorrow to pay rent", False, at(1, 9)),              # day only: 9 AM
    ("remind me on Friday at 5 pm to submit the form", False, at(6, 17)),
    ("remind me on Saturday to mow", False, at(7, 9)),                # today is Saturday: next week
    ("remind me tonight at 8 to lock up", False, at(0, 20)),
    ("remind me tomorrow morning at 7 to run", False, at(1, 7)),
    ("remind me at noon to eat", False, at(0, 12)),
    ("remind me at half past four to leave", False, at(0, 16, 30)),
    ("remind me at six thirty to cook", False, at(0, 18, 30)),
    ("set an alarm for 6:30", True, at(0, 18, 30)),   # no day, no am/pm: the next 6:30 (said at 10 AM: 6:30 PM)
    ("wake me up at 7 tomorrow", True, at(1, 7)),                     # alarms with a day: morning
    ("set an alarm for 20 minutes", True, NOW + dt.timedelta(minutes=20)),
    ("set an alarm for 6:30 pm", True, at(0, 18, 30)),
    ("remind me to call the vet", False, None),
    ("what's the weather", False, None),
])
def test_parse_when(text, alarm, want):
    assert parse_when(text, NOW, alarm) == want


@pytest.mark.parametrize("text,want", [
    ("remind me at 3 to call the vet", "call the vet"),
    ("Remind me to call my mom tomorrow at 9 am.", "call your mom"),
    ("remind me in 20 minutes to check the oven please", "check the oven"),
    ("remind me that I have a dentist appointment on Friday", "you have a dentist appointment"),
    ("set a reminder for 5 pm to pick up the kids", "pick up the kids"),
    ("remind me at 3", ""),
])
def test_what_to_remind(text, want):
    assert what_to_remind(text) == want


@pytest.fixture
def rem(ctx):
    ctx.clock.t = NOW.timestamp()
    return Reminders(ctx)


def test_not_reminder_commands(rem):
    for t in ["what's the weather", "set a timer for 5 minutes", "remember my wife is Robin", "how long is a marathon"]:
        assert rem.handle(t) is None, t


def test_alarm_said_at_night_means_morning(rem, ctx):
    ctx.clock.t = at(0, 22).timestamp()
    assert rem.handle("set an alarm for 6:30") == "Okay, alarm set for 6:30 AM tomorrow."


def test_set_list_cancel(rem):
    assert rem.handle("remind me at 3 to call the vet") == "Okay, I'll remind you to call the vet at 3 PM today."
    assert rem.handle("wake me up at 6:30 am") == "Okay, alarm set for 6:30 AM tomorrow."
    assert rem.handle("remind me on Friday at noon to pay rent") == "Okay, I'll remind you to pay rent at noon on Friday."
    r = rem.handle("what reminders do I have?")
    assert r == ("You have 3 set: call the vet at 3 PM today, an alarm at 6:30 AM tomorrow, "
                 "and pay rent at noon on Friday."), r
    assert rem.handle("cancel the vet reminder") == "Okay, cancelled call the vet at 3 PM today."
    assert rem.handle("cancel my alarm") == "Okay, cancelled an alarm at 6:30 AM tomorrow."
    assert rem.handle("cancel all reminders") == "Okay, cancelled pay rent at noon on Friday."
    assert rem.handle("do I have any alarms") == "You have no reminders or alarms set."


def test_ambiguous_cancel_asks(rem):
    rem.handle("remind me at 3 to call the vet")
    rem.handle("remind me at 4 to walk the dog")
    assert rem.handle("cancel the reminder").startswith("Which one?")
    assert rem.handle("cancel the 4 pm reminder") == "Okay, cancelled walk the dog at 4 PM today."


def test_asks_when_then_uses_the_answer(rem):
    assert rem.handle("remind me to call the vet", conv_id=1) == "When should I remind you?"
    assert rem.handle("at 4", conv_id=1) == "Okay, I'll remind you to call the vet at 4 PM today."
    assert rem.handle("at 5", conv_id=1) is None  # the question was answered once


def test_alarm_needs_a_time(rem):
    assert rem.handle("set an alarm") == "What time should I set the alarm for?"


def test_reminder_rings_and_repeats_once(rem, ctx):
    rem.handle("remind me in 10 minutes to check the oven", source="headset")
    ctx.clock.t += 599
    rem.tick()
    assert ctx.notices == []
    ctx.clock.t += 2
    rem.tick()
    assert [(n.text, n.source, n.alarm) for n in ctx.notices] == [("Reminder: check the oven.", "headset", True)]
    ctx.clock.t += 61
    rem.tick()
    ctx.clock.t += 61
    rem.tick()
    assert len(ctx.notices) == 2 and rem.active() == []


def test_alarm_rings_until_silenced_and_snoozes(rem, ctx):
    rem.handle("set an alarm for 10:05 am")
    ctx.clock.t += 5 * 60
    rem.tick()
    assert ctx.notices[-1].text == "It's 10:05 AM. This is your alarm."
    ctx.clock.t += 30
    rem.tick()
    assert len(ctx.notices) == 2
    assert rem.handle("snooze") == "Okay, snoozing for 9 minutes."
    ctx.clock.t += 9 * 60 + 1
    rem.tick()
    assert ctx.notices[-1].text == "It's 10:14 AM. This is your alarm."
    rem.on_wake("headset")
    ctx.clock.t += 31
    rem.tick()
    assert len(ctx.notices) == 3


def test_missed_while_off_is_told_once(rem, ctx):
    rem.handle("remind me at 3 to call the vet")
    ctx.clock.t = at(0, 17).timestamp()  # restarted at 5 PM
    again = Reminders(ctx)
    again.tick()
    ctx.clock.t += 120
    again.tick()
    assert [n.text for n in ctx.notices] == ["While I wasn't running, you had a reminder at 3 PM: call the vet."]


def test_saved_in_database(rem, ctx):
    rem.handle("remind me tomorrow to pay rent", source="chat")
    assert [(r["text"], r["source"]) for r in Reminders(ctx).active()] == [("pay rent", "chat")]


def test_bare_stop_silences_a_ringing_reminder_and_says_nothing(ctx):
    from types import SimpleNamespace
    from voiceloop.skills.reminders import Reminders
    r = Reminders(ctx)
    r.ringer.add("x", lambda n, late: "Reminder: check the oven.", "chat", rings=5, repeat_s=30, kind="reminder")
    turn = SimpleNamespace(text="enough", source="chat", conversation=SimpleNamespace(id=1))
    assert r.commands(turn) == "" and r.ringer.ringing == []


def test_list_groups_reminders_per_appointment(rem):
    now = rem.now()
    event = now + dt.timedelta(days=5)
    for before in (dt.timedelta(days=1), dt.timedelta(hours=1)):
        rem._insert("reminder", "your haircut", event - before, "test", event=event)
    r = rem._list()
    assert r.count("your haircut") == 1 and "reminders at" in r and r.startswith("You have "), r
    assert "set:" not in r  # one appointment, not two


def test_due_reminder_also_goes_to_telegram(rem, monkeypatch):
    sent = []
    monkeypatch.setattr("voiceloop.skills.reminders.telegram.configured", lambda s: True)
    monkeypatch.setattr("voiceloop.skills.reminders.telegram.send", lambda s, m, log=None: sent.append(m))
    rem._to_telegram("Reminder: call the vet.", "chat")
    rem._to_telegram("Reminder: call the vet.", "telegram")  # already rings on Telegram
    import time as _t
    _t.sleep(0.1)
    assert sent == ["Reminder: call the vet."]
