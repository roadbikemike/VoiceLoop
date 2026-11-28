"""Calendar skill: exact dates and holidays in the prompt (the model got 'two days ago' wrong on its own)."""
import datetime as dt

import pytest

from voiceloop.skills.calendar import Calendar, Holidays, calendar_text


def test_two_days_ago_was_thanksgiving():
    text = calendar_text(dt.date(2026, 11, 28), Holidays("US"))
    assert "- Thursday November 26, 2026 (2 days ago): Thanksgiving Day" in text
    assert "- Saturday November 28, 2026 (today)" in text
    assert "Christmas Day" in text and "(tomorrow)" in text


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
