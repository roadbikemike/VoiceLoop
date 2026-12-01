"""Watches: check something on the web on a schedule, say when it changes. Written 2026-11-30 before the skill.
Fake search pages and a fake extractor: no network, no model."""
import re
from types import SimpleNamespace

import pytest

from voiceloop.db import DB
from voiceloop.skills.watches import DAY, HOUR, Watches, parse_every, say_every

HOUSE = "the price of 12 Oak Street"


class FakeSearch:
    """Each search returns the current page; the extractor 'model' copies the first $ amount it sees (or `invent`)."""

    def __init__(self, page):
        self.page, self.queries, self.up = page, [], True

    def enabled(self):
        return True

    def tools(self):
        return [SimpleNamespace(name="web_search")] if self.up else []

    def _search(self, name, args):
        self.queries.append(args["search_queries"][0])
        return self.page


@pytest.fixture
def w(ctx):
    ctx.skills["web_search"] = search = FakeSearch("12 Oak Street, listed for $425,000. 3 beds.")
    ctx.invent = None

    def extract(prompt):
        if ctx.invent:
            return {"value": ctx.invent}
        m = re.search(r"\$[\d,]+", prompt.split("From these results")[0])
        return {"value": m.group(0) if m else ""}
    ctx.llm.json_reply = extract
    skill = Watches(ctx)
    skill.search = search
    return skill


def rows(ctx):
    return ctx.db.query("SELECT * FROM watches WHERE state = 'active'")


def later(ctx, w, seconds):
    ctx.clock.t += seconds
    w.tick()


def test_set_defaults_to_daily_and_says_the_value(w, ctx):
    reply = w.handle("watch the price of 12 Oak Street", "chat")
    assert reply == "Okay, I'll check the price of 12 Oak Street daily. It's $425,000 now."
    [r] = rows(ctx)
    assert r["every_s"] == DAY and r["value"] == "$425,000" and r["source"] == "chat"


@pytest.mark.parametrize("text, every", [
    ("let me know if the price of 12 Oak Street changes, check every hour", HOUR),
    ("keep an eye on the price of 12 Oak Street weekly", 7 * DAY),
    ("watch the price of 12 Oak Street every 3 days", 3 * DAY),
])
def test_interval_from_the_request(w, ctx, text, every):
    assert "the price of 12 Oak Street" in w.handle(text, "chat")
    assert rows(ctx)[0]["every_s"] == every and rows(ctx)[0]["subject"] == HOUSE


def test_faster_than_hourly_is_capped(w, ctx):
    reply = w.handle("watch the price of 12 Oak Street every 10 minutes", "chat")
    assert "every hour" in reply and "Hourly is as often as I check" in reply
    assert rows(ctx)[0]["every_s"] == HOUR


def test_watch_that_uses_the_previous_question(w, ctx):
    reply = w.handle("watch that", "chat", previous="Can you tell me the asking price for 12 Oak Street?")
    assert "the asking price for 12 Oak Street" in reply and "$425,000" in reply
    assert w.search.queries[0].startswith("the asking price for 12 Oak Street")


def test_a_value_not_in_the_results_is_refused(w, ctx):
    ctx.invent = "$399,000"
    assert w.handle("watch the price of 12 Oak Street", "chat").startswith("I couldn't find")
    assert rows(ctx) == []


def test_change_is_reported_only_after_a_second_check_agrees(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    assert ctx.notices == [] and rows(ctx)[0]["next_at"] == ctx.clock.t + HOUR  # re-check soon, say nothing yet
    later(ctx, w, HOUR)
    assert [n.text for n in ctx.notices] == ["The price of 12 Oak Street dropped from $425,000 to $410,000."]
    assert ctx.notices[0].source == "chat" and rows(ctx)[0]["value"] == "$410,000"
    later(ctx, w, DAY)  # same again: no repeat
    assert len(ctx.notices) == 1


def test_one_misread_is_not_a_change(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.search.page = "Similar home nearby: $899,000."
    later(ctx, w, DAY)
    w.search.page = "12 Oak Street, listed for $425,000."
    later(ctx, w, HOUR)
    assert ctx.notices == [] and rows(ctx)[0]["value"] == "$425,000"


def test_same_price_written_differently_is_not_a_change(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.search.page = "Asking $425000"
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert ctx.notices == []


def test_missing_three_times_is_reported_once(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.search.page = "No results."
    for _ in range(5):
        later(ctx, w, DAY)
    assert [n.text for n in ctx.notices] == [
        "I couldn't find the price of 12 Oak Street the last 3 times I checked. It may have been taken down."]


def test_search_down_retries_without_counting_a_miss(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.search.up = False
    later(ctx, w, DAY)
    r = rows(ctx)[0]
    assert r["misses"] == 0 and r["next_at"] == ctx.clock.t + HOUR


def test_survives_a_restart_and_catches_up_once(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    fresh = Watches(ctx)  # a new process: same database
    w.search.queries.clear()
    ctx.clock.t += 5 * DAY  # off for five days
    fresh.tick()
    assert len(w.search.queries) == 1 and rows(ctx)[0]["next_at"] == ctx.clock.t + DAY


def test_list_and_stop(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    assert w.handle("what are you watching?", "chat") == \
        "I'm watching the price of 12 Oak Street, $425,000, checked daily."
    assert w.handle("stop watching Oak Street", "chat") == "Okay, I stopped watching the price of 12 Oak Street."
    assert rows(ctx) == [] and w.handle("what are you watching", "chat") == "I'm not watching anything."


@pytest.mark.parametrize("text", [
    "I want to watch a movie", "let's watch the game", "let me know when you're ready",
    "remind me to watch the oven", "what's the price of 12 Oak Street"])
def test_not_a_watch(w, ctx, text):
    assert w.handle(text, "chat") is None


def test_prompt_lists_watches(w, ctx):
    assert w.prompt() == ""
    w.handle("watch the price of 12 Oak Street", "chat")
    assert "the price of 12 Oak Street: $425,000" in w.prompt()


def test_migration_adds_the_table(tmp_path):
    db = DB(str(tmp_path / "x.db"))
    assert db.query("SELECT * FROM watches") == []


def test_parse_every():
    assert parse_every("check daily") == DAY and parse_every("once a week") == 7 * DAY
    assert parse_every("every 2 hours") == 2 * HOUR and parse_every("watch the house") is None


# ----- Telegram (2026-11-30, written before the code) -----
from voiceloop import telegram  # noqa: E402


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(telegram, "send", lambda settings, text, **kw: out.append(text) or True)
    return out


@pytest.mark.parametrize("text", [
    "watch the price of 12 Oak Street and send me a telegram if it changes",
    "telegram me if the price of 12 Oak Street changes",
    "let me know on telegram if the price of 12 Oak Street changes"])
def test_telegram_asked_for(w, ctx, sent, text):
    reply = w.handle(text, "chat")
    assert reply == "Okay, I'll check the price of 12 Oak Street daily and send changes to Telegram. It's $425,000 now."
    assert rows(ctx)[0]["telegram"] == 1


def test_change_goes_to_telegram_too(w, ctx, sent):
    w.handle("watch the price of 12 Oak Street and text me on telegram", "chat")
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert sent == ["The price of 12 Oak Street dropped from $425,000 to $410,000."] and len(ctx.notices) == 1


def test_no_telegram_unless_asked(w, ctx, sent):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert sent == [] and len(ctx.notices) == 1


def test_turn_telegram_on_for_an_existing_watch(w, ctx, sent):
    w.handle("watch the price of 12 Oak Street", "chat")
    assert w.handle("send the Oak Street watch to telegram", "chat") == \
        "Okay, changes to the price of 12 Oak Street will go to Telegram too."
    assert rows(ctx)[0]["telegram"] == 1


def test_telegram_not_set_up_says_so(w, ctx, monkeypatch):
    monkeypatch.setattr(telegram, "configured", lambda settings: False)
    reply = w.handle("telegram me if the price of 12 Oak Street changes", "chat")
    assert reply.startswith("Telegram isn't set up") and rows(ctx) == []


def test_read_settings_without_exposing(tmp_path, settings):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nexport TELEGRAM_BOT_TOKEN='123456:abc'\nTELEGRAM_HOME_CHANNEL=555\n")
    settings.telegram_env = str(env)
    assert telegram.configured(settings) and telegram.read(settings) == ("123456:abc", "555")
    assert telegram.hide("bad url https://api.telegram.org/bot123456:abcdefghijklmnopqrstuvwxyz/sendMessage") == \
        "bad url https://api.telegram.org/bot<hidden>/sendMessage"
    settings.telegram_env = str(tmp_path / "missing")
    assert not telegram.configured(settings)


# ----- changing how often (2026-11-30, written before the code) -----
@pytest.mark.parametrize("text, every", [
    ("check it every week instead", 7 * DAY),
    ("change the Oak Street watch to hourly", HOUR),
    ("make the Oak Street watch check every 2 days", 2 * DAY),
    ("check the Oak Street watch daily", DAY),
])
def test_change_how_often(w, ctx, text, every):
    w.handle("watch the price of 12 Oak Street every 3 days", "chat")
    assert w.handle(text, "chat") == f"Okay, I'll check the price of 12 Oak Street {say_every(every)} now."
    r = rows(ctx)[0]
    assert r["every_s"] == every and r["next_at"] == ctx.clock.t + every


def test_change_how_often_is_capped_and_needs_a_watch(w, ctx):
    assert w.handle("check it every week instead", "chat") == "I'm not watching anything."
    w.handle("watch the price of 12 Oak Street", "chat")
    assert "every hour" in w.handle("check it every 5 minutes instead", "chat") and rows(ctx)[0]["every_s"] == HOUR


def test_change_how_often_asks_which(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    w.handle("watch the price of 9 Elm Road", "chat")
    assert w.handle("check it weekly instead", "chat").startswith("Which one?")
    assert w.handle("check the Elm Road watch weekly", "chat") == \
        "Okay, I'll check the price of 9 Elm Road weekly now."


def test_watch_that_every_hour_is_still_a_new_watch(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    reply = w.handle("watch that every hour", "chat", previous="what's the price of 9 Elm Road?")
    assert reply.startswith("Okay, I'll check the price of 9 Elm Road every hour") and len(rows(ctx)) == 2


# ----- more ways to say how often; never guess (2026-11-30, written before the code) -----
@pytest.mark.parametrize("text, every", [
    ("twice a day", 12 * HOUR), ("three times a day", 8 * HOUR), ("4 times a day", 6 * HOUR),
    ("twice a week", int(3.5 * DAY)), ("every other day", 2 * DAY), ("every other week", 14 * DAY),
    ("once a day", DAY)])
def test_parse_more_intervals(text, every):
    assert parse_every(text) == every


ASK = "How often should I check? Say something like every 12 hours, daily, or weekly."


@pytest.mark.parametrize("text", [
    "watch the price of 12 Oak Street every morning",
    "watch the price of 12 Oak Street a few times a week"])
def test_unreadable_interval_asks_instead_of_daily(w, ctx, text):
    assert w.handle(text, "chat", conv_id=1) == ASK and rows(ctx) == []
    assert w.handle("every 12 hours", "chat", conv_id=1).startswith(
        "Okay, I'll check the price of 12 Oak Street every 12 hours.")


def test_unreadable_change_asks(w, ctx):
    w.handle("watch the price of 12 Oak Street", "chat")
    assert w.handle("check it less often instead", "chat", conv_id=1) == ASK
    assert w.handle("weekly", "chat", conv_id=1) == "Okay, I'll check the price of 12 Oak Street weekly now."


def test_twice_a_day_on_a_new_watch(w, ctx):
    assert w.handle("watch the price of 12 Oak Street twice a day", "chat").startswith(
        "Okay, I'll check the price of 12 Oak Street every 12 hours.")


def test_pending_question_is_dropped_by_an_unrelated_answer(w, ctx):
    w.handle("watch the price of 12 Oak Street every morning", "chat", conv_id=1)
    assert w.handle("what's the weather", "chat", conv_id=1) is None
    assert w.handle("daily", "chat", conv_id=1) is None and rows(ctx) == []


def test_instructions_say_watches_are_set_by_voice():
    from voiceloop.core import SYSTEM
    assert "Watches" in SYSTEM and "every 12 hours" in SYSTEM


def test_no_skill_hook_is_overridden_by_accident(w):
    """Live crash 2026-11-30: a method named check() replaced the sentence-check hook (check(turn, sentence))."""
    import inspect
    from voiceloop.base import Skill
    for name in ("commands", "tools", "prompt", "before_llm", "check", "after_turn", "start", "on_wake", "enabled"):
        mine, base = inspect.signature(getattr(Watches, name)), inspect.signature(getattr(Skill, name))
        assert list(mine.parameters) == list(base.parameters), name
    assert w.check(None, "I'm watching the price of 12 Oak Street.") is None


def test_telegram_shows_in_list_and_prompt(w, ctx, sent):
    """Live 2026-11-30: asked "you will send me a telegram if it changes?", the model said it doesn't send Telegrams."""
    w.handle("telegram me if the price of 12 Oak Street changes", "chat")
    assert w.handle("what are you watching", "chat") == \
        "I'm watching the price of 12 Oak Street, $425,000, checked daily, with Telegram alerts."
    assert "changes are also sent to the user's Telegram" in w.prompt()
