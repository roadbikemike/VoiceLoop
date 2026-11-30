"""Calendar skill: exact dates and holidays in the prompt (the model got 'two days ago' wrong on its own)."""
import datetime as dt

import pytest

from voiceloop.skills.calendar import Calendar, Holidays, calendar_text, next_dates, next_dates_text


def test_two_days_ago_was_thanksgiving():
    text = calendar_text(dt.date(2026, 11, 28), Holidays("US"))
    assert "- Thursday November 26, 2026 (2 days ago): Thanksgiving Day" in text
    assert "- Saturday November 28, 2026 (today)" in text
    assert "Christmas Day" in text and "(tomorrow)" in text


NOTES = ["Sam's birthday is April 14th, 2009", "Robin's birthday is June 9, 2005",
         "Pat's birthday is March 3, 1979", "Our anniversary is Sept. 3, 2001", "Likes coffee", "Moved here in May 2015"]


def test_next_dates_wrap_into_next_year():
    rows = next_dates(NOTES, dt.date(2026, 11, 30))
    assert [(n.isoformat(), days, years) for n, days, _, years in rows] == [
        ("2027-03-03", 93, 48), ("2027-04-14", 135, 18), ("2027-06-09", 191, 22), ("2027-09-03", 277, 26)]


def test_next_dates_text():
    text = next_dates_text(NOTES, dt.date(2026, 11, 30))
    assert "- Pat's birthday is March 3, 1979: next on Wednesday March 3, 2027 (in 93 days; turns 48)" in text
    assert "anniversary is Sept. 3, 2001: next on Friday September 3, 2027 (in 277 days; 26 years)" in text
    assert "coffee" not in text and "May 2015" not in text


@pytest.mark.parametrize("note, today, expect", [
    ("Sam's birthday is November 30", dt.date(2026, 11, 30), "(today)"),           # today, no year: no age
    ("Sam's birthday is December 1, 2000", dt.date(2026, 11, 30), "(tomorrow; turns 26)"),
    ("Sam's birthday is Feb 29, 2000", dt.date(2026, 11, 30), None),               # not in 2027: skipped
])
def test_next_dates_edges(note, today, expect):
    text = next_dates_text([note], today)
    assert (expect in text) if expect else text == ""


def test_prompt_lists_dates_from_notes(ctx):
    from voiceloop.skills.memory import Memory
    ctx.clock.t = dt.datetime(2026, 11, 30, 12).timestamp()
    ctx.skills["memory"] = mem = Memory(ctx)
    mem.add("Pat's birthday is March 3, 1979", "family")
    assert "next on Wednesday March 3, 2027 (in 93 days; turns 48)" in Calendar(ctx).prompt()


def test_instructions_file_is_the_system_prompt():
    from voiceloop.core import SYSTEM, load_instructions
    assert SYSTEM == load_instructions() and "spoken aloud" in SYSTEM and "Never say you can't save" in SYSTEM


def test_prompt_uses_the_clock(ctx):
    ctx.clock.t = dt.datetime(2026, 7, 3, 12).timestamp()
    assert "(tomorrow): Independence Day" in Calendar(ctx).prompt()


@pytest.mark.live
def test_model_answers_from_the_calendar(settings, live_model):
    from voiceloop.core import Assistant
    from voiceloop.db import DB
    settings.model, settings.mcp_url = live_model, ""
    a = Assistant(settings, db=DB(settings.db_path), log=lambda m: None, clock=lambda: dt.datetime(2026, 11, 28, 12).timestamp())
    r = a.handle("What holiday was two days ago?", a.conversation("chat"))
    assert "thanksgiving" in r.text.lower() and "27" not in r.text, r.text
