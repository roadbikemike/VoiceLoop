"""Watches: check something on the web on a schedule, say when it changes.
The model picks a tool (add_watch, stop_watches, ...); these tests call the tools directly, so they cover what the
code does with a request and what it reports. Whether the real model picks the right tool is measured separately by
tools/watch_tools_test.py (69/69 runs on 2026-12-01). Fake search pages and a fake extractor: no network, no model.
The tests of the earlier regex commands are kept in git history; they covered words the model now reads."""
import re
from types import SimpleNamespace

import pytest

from voiceloop import telegram
from voiceloop.base import Said
from voiceloop.db import DB
from voiceloop.skills.watches import ABOUT_WATCH, DAY, HOUR, WATCH_TOOLS, Watches, say_every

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


def call(w, name, **args):
    """What the model's tool call does."""
    return {t.name: t for t in w.tools()}[name].fn(**args)


def add(w, subject=HOUSE, **args):
    return str(call(w, "add_watch", subject=subject, **args))


def rows(ctx):
    return ctx.db.query("SELECT * FROM watches WHERE state = 'active'")


def later(ctx, w, seconds):
    ctx.clock.t += seconds
    w.tick()


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(telegram, "send", lambda settings, text, **kw: out.append(text) or True)
    monkeypatch.setattr(telegram, "configured", lambda settings: True)  # never the real file (conftest)
    return out


# ----- starting, stopping, listing -----
def test_add_defaults_to_daily_and_says_the_value(w, ctx):
    assert add(w) == "Okay, I'll check the price of 12 Oak Street daily. It's $425,000 now."
    [r] = rows(ctx)
    assert r["every_s"] == DAY and r["value"] == "$425,000" and r["source"] == ""


@pytest.mark.parametrize("hours, every", [(1, HOUR), (168, 7 * DAY), (72, 3 * DAY), (12, 12 * HOUR)])
def test_interval_in_hours(w, ctx, hours, every):
    add(w, every_hours=hours)
    assert rows(ctx)[0]["every_s"] == every


def test_faster_than_hourly_is_capped(w, ctx):
    reply = add(w, every_hours=1 / 6)
    assert "every hour" in reply and "Hourly is as often as I check" in reply
    assert rows(ctx)[0]["every_s"] == HOUR


def test_tools_report_in_the_codes_words(w, ctx):
    """Said: the model says nothing more that turn, so it can't claim what the code did not do."""
    assert isinstance(call(w, "add_watch", subject=HOUSE), Said)
    wid = rows(ctx)[0]["id"]
    assert isinstance(call(w, "list_watches"), Said)
    assert isinstance(call(w, "watch_details", watch_id=wid), Said)
    assert isinstance(call(w, "change_watch", watch_id=wid, every_hours=6), Said)
    assert isinstance(call(w, "stop_watches", watch_ids=[wid]), Said)


def test_list_and_stop(w, ctx):
    add(w)
    assert str(call(w, "list_watches")) == "I'm watching the price of 12 Oak Street, $425,000, checked daily."
    wid = rows(ctx)[0]["id"]
    assert str(call(w, "stop_watches", watch_ids=[wid])) == "Okay, I stopped watching the price of 12 Oak Street."
    assert rows(ctx) == [] and str(call(w, "list_watches")) == "I'm not watching anything."


def test_stop_both_and_one_of_two(w, ctx):
    add(w)
    w.search.page = "9 Elm Road, listed for $300,000."
    add(w, "the price of 9 Elm Road")
    a, b = [r["id"] for r in rows(ctx)]
    assert str(call(w, "stop_watches", watch_ids=[a])).startswith("Okay, I stopped watching the price of 12 Oak")
    assert len(rows(ctx)) == 1
    add(w, "the price of 7 Pine Lane")
    assert str(call(w, "stop_watches", watch_ids=[r["id"] for r in rows(ctx)], several_on_purpose=True)) == \
        "Okay, I stopped all 2 watches."
    assert rows(ctx) == []


def test_a_wrong_id_is_answered_with_the_right_ones_so_the_model_can_retry(w, ctx):
    add(w)
    reply = call(w, "stop_watches", watch_ids=["nope"])
    assert not isinstance(reply, Said) and rows(ctx)[0]["id"] in reply and HOUSE in reply
    assert len(rows(ctx)) == 1
    for name, args in (("change_watch", {"watch_id": "nope"}), ("watch_details", {"watch_id": "nope"})):
        assert not isinstance(call(w, name, **args), Said)


def test_same_watch_twice_is_refused(w, ctx):
    add(w)
    assert add(w).startswith("I'm already watching")
    assert len(rows(ctx)) == 1


def test_at_most_twenty(w, ctx):
    for i in range(20):
        add(w, f"the price of {i} Oak Street")
    assert "already watching 20" in add(w, "the price of 99 Oak Street")


def test_change_watch(w, ctx, sent):
    add(w)
    wid = rows(ctx)[0]["id"]
    assert str(call(w, "change_watch", watch_id=wid, every_hours=168)) == \
        "Okay, the price of 12 Oak Street is checked weekly."
    assert str(call(w, "change_watch", watch_id=wid, telegram=True)) == \
        "Okay, the price of 12 Oak Street is checked weekly and changes go to Telegram."
    assert rows(ctx)[0]["every_s"] == 7 * DAY and rows(ctx)[0]["telegram"] == 1
    call(w, "change_watch", watch_id=wid, telegram=False)
    assert rows(ctx)[0]["telegram"] == 0


def test_the_source_of_the_turn_is_remembered(w, ctx):
    w.before_llm(SimpleNamespace(source="telegram"))
    add(w)
    assert rows(ctx)[0]["source"] == "telegram"


# ----- looking things up -----
def test_a_value_not_in_the_results_is_refused(w, ctx):
    ctx.invent = "$399,000"
    assert add(w).startswith("I couldn't find")
    assert rows(ctx) == []


def test_search_down_says_so(w, ctx):
    w.search.up = False
    assert add(w).startswith("Web search isn't working") and rows(ctx) == []


def test_change_is_reported_only_after_a_second_check_agrees(w, ctx):
    w.before_llm(SimpleNamespace(source="chat"))
    add(w)
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    assert ctx.notices == [] and rows(ctx)[0]["next_at"] == ctx.clock.t + HOUR  # re-check soon, say nothing yet
    later(ctx, w, HOUR)
    assert [n.text for n in ctx.notices] == ["The price of 12 Oak Street dropped from $425,000 to $410,000."]
    assert ctx.notices[0].source == "chat" and rows(ctx)[0]["value"] == "$410,000"
    later(ctx, w, DAY)  # same again: no repeat
    assert len(ctx.notices) == 1


def test_one_misread_is_not_a_change(w, ctx):
    add(w)
    w.search.page = "Similar home nearby: $899,000."
    later(ctx, w, DAY)
    w.search.page = "12 Oak Street, listed for $425,000."
    later(ctx, w, HOUR)
    assert ctx.notices == [] and rows(ctx)[0]["value"] == "$425,000"


def test_same_price_written_differently_is_not_a_change(w, ctx):
    add(w)
    w.search.page = "Asking $425000"
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert ctx.notices == []


def test_missing_three_times_is_reported_once(w, ctx):
    add(w)
    w.search.page = "No results."
    for _ in range(5):
        later(ctx, w, DAY)
    assert [n.text for n in ctx.notices] == [
        "I couldn't find the price of 12 Oak Street the last 3 times I checked. It may have been taken down."]


def test_search_down_retries_without_counting_a_miss(w, ctx):
    add(w)
    w.search.up = False
    later(ctx, w, DAY)
    r = rows(ctx)[0]
    assert r["misses"] == 0 and r["next_at"] == ctx.clock.t + HOUR


def test_survives_a_restart_and_catches_up_once(w, ctx):
    add(w)
    fresh = Watches(ctx)  # a new process: same database
    w.search.queries.clear()
    ctx.clock.t += 5 * DAY  # off for five days
    fresh.tick()
    assert len(w.search.queries) == 1 and rows(ctx)[0]["next_at"] == ctx.clock.t + DAY


def test_migration_adds_the_table(tmp_path):
    db = DB(str(tmp_path / "x.db"))
    assert db.query("SELECT * FROM watches") == []


def test_say_every():
    assert [say_every(s) for s in (HOUR, DAY, 7 * DAY, 12 * HOUR, 3 * DAY, 90 * 60)] == [
        "every hour", "daily", "weekly", "every 12 hours", "every 3 days", "every 90 minutes"]


# ----- Telegram -----
def test_telegram_asked_for(w, ctx, sent):
    assert add(w, telegram=True) == \
        "Okay, I'll check the price of 12 Oak Street daily and send changes to Telegram. It's $425,000 now."
    assert rows(ctx)[0]["telegram"] == 1


def test_change_goes_to_telegram_too(w, ctx, sent):
    add(w, telegram=True)
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert sent == ["The price of 12 Oak Street dropped from $425,000 to $410,000."] and len(ctx.notices) == 1


def test_no_telegram_unless_asked(w, ctx, sent):
    add(w)
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert sent == [] and len(ctx.notices) == 1


def test_telegram_not_set_up_says_so(w, ctx, monkeypatch):
    monkeypatch.setattr(telegram, "configured", lambda settings: False)
    assert add(w, telegram=True).startswith("Telegram isn't set up") and rows(ctx) == []
    add(w)
    reply = call(w, "change_watch", watch_id=rows(ctx)[0]["id"], telegram=True)
    assert str(reply) == "Telegram isn't set up on this computer." and rows(ctx)[0]["telegram"] == 0


def test_read_settings_without_exposing(tmp_path, settings):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nexport TELEGRAM_BOT_TOKEN='123456:abc'\nTELEGRAM_HOME_CHANNEL=555\n")
    settings.telegram_env = str(env)
    assert telegram.configured(settings) and telegram.read(settings) == ("123456:abc", "555")
    assert telegram.hide("bad url https://api.telegram.org/bot123456:abcdefghijklmnopqrstuvwxyz/sendMessage") == \
        "bad url https://api.telegram.org/bot<hidden>/sendMessage"
    env.write_text("TELEGRAM_BOT_TOKEN=123456:abc\n")
    assert not telegram.configured(settings)


def test_telegram_shows_in_list_and_prompt(w, ctx, sent):
    """Live 2026-11-30: asked "you will send me a telegram if it changes?", the model said it doesn't send Telegrams."""
    add(w, telegram=True)
    assert str(call(w, "list_watches")) == \
        "I'm watching the price of 12 Oak Street, $425,000, checked daily, with Telegram alerts."
    assert "changes sent to Telegram" in w.prompt()


def test_watch_set_from_telegram_is_not_sent_twice(w, ctx, sent):
    """Set from Telegram: its notices already go to Telegram (the bridge), so no second copy."""
    w.before_llm(SimpleNamespace(source="telegram"))
    add(w, telegram=True)
    w.search.page = "12 Oak Street, now $410,000."
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert sent == [] and [(n.source, n.text[:9]) for n in ctx.notices] == [("telegram", "The price")]


# ----- sources: where the value was read (2026-12-01) -----
def page(*sites):
    """Search text in the format web_search.condense makes: [title] (age) url, then the text."""
    return "\n\n".join(f"[{host}] (no date, may be out of date) https://{host}/home/12-oak\n{text}"
                       for host, text in sites)


OAK = ("trulia.com", "12 Oak Street, for sale $425,000."), ("homes.com", "12 Oak Street estimate $315,587.")


def test_new_watch_saves_and_says_the_pages_it_read(w, ctx):
    w.search.page = page(*OAK)
    assert add(w).endswith("It's $425,000 now, from trulia.com.")
    assert rows(ctx)[0]["sources"] == "https://trulia.com/home/12-oak"


def test_a_number_from_another_site_is_ignored(w, ctx):
    w.search.page = page(*OAK)
    add(w)
    w.search.page = page(("homes.com", "12 Oak Street $315,587."), ("realtor.com", "12 Oak Street $299,000."))
    for _ in range(3):  # three misses: nothing from trulia.com was ever read
        later(ctx, w, DAY)
    assert rows(ctx)[0]["value"] == "$425,000" and rows(ctx)[0]["misses"] == 3
    assert "last 3 times" in ctx.notices[0].text


def test_change_alert_carries_the_link_to_telegram_not_the_spoken_notice(w, ctx, sent):
    w.search.page = page(*OAK)
    add(w, telegram=True)
    w.search.page = page(("trulia.com", "12 Oak Street, for sale $410,000."))
    later(ctx, w, DAY)
    later(ctx, w, HOUR)
    assert ctx.notices[0].text == "The price of 12 Oak Street dropped from $425,000 to $410,000."
    assert sent[-1].endswith("\nhttps://trulia.com/home/12-oak")


def test_old_watch_learns_its_source_from_a_matching_reading(w, ctx):
    add(w)
    assert rows(ctx)[0]["sources"] is None
    w.search.page = page(*OAK)
    later(ctx, w, DAY)
    assert rows(ctx)[0]["sources"] == "https://trulia.com/home/12-oak"


def test_details_say_the_site(w, ctx):
    w.search.page = page(*OAK)
    add(w)
    reply = str(call(w, "watch_details", watch_id=rows(ctx)[0]["id"]))
    assert "reading it from trulia.com" in reply and "$425,000" in reply


def test_details_without_a_saved_source_say_so(w, ctx):
    add(w)
    assert "searching the web for it" in str(call(w, "watch_details", watch_id=rows(ctx)[0]["id"]))


def test_prompt_lists_ids_and_sources(w, ctx):
    assert "None right now" in w.prompt()
    w.search.page = page(*OAK)
    add(w)
    p = w.prompt()
    assert f"id {rows(ctx)[0]['id']}: the price of 12 Oak Street, now $425,000" in p and "read from trulia.com" in p


# ----- the model's own words (check) -----
def turn(*tools):
    return SimpleNamespace(tools_used=list(tools), source="chat")


@pytest.mark.parametrize("sentence", [
    "I am no longer watching the price of 12 Oak Street.", "Okay, I stopped watching it.",
    "I've stopped all the watches.", "The watches have been stopped successfully."])
def test_a_stop_claim_is_replaced_unless_a_stop_really_happened(w, ctx, sentence):
    add(w)
    assert w.check(turn(), sentence) == "Sorry, I didn't change any watches."
    call(w, "stop_watches", watch_ids=[rows(ctx)[0]["id"]])
    assert w.check(turn("stop_watches"), sentence) is None


def test_a_refused_tool_does_not_excuse_the_claim(w, ctx):
    """2026-12-01: a wrong id came back as text, and the model said "the watches have been stopped successfully"."""
    add(w)
    call(w, "stop_watches", watch_ids=["nope"])
    assert w.check(turn("stop_watches"), "The watches have been stopped successfully.") == \
        "Sorry, I didn't change any watches."
    assert len(rows(ctx)) == 1


@pytest.mark.parametrize("sentence", [
    "I am now watching the price of 7 Pine Lane.", "I'll watch it every 6 hours.",
    "I have set up a watch for 7 Pine Lane."])
def test_a_start_claim_is_replaced_unless_a_watch_really_started(w, ctx, sentence):
    add(w)
    w.before_llm(turn())
    assert w.check(turn(), sentence).startswith("Sorry, I didn't start a watch")
    add(w, "the price of 7 Pine Lane")
    assert w.check(turn("add_watch"), sentence) is None


def test_a_true_statement_about_a_watch_that_exists_passes(w, ctx):
    add(w)
    assert w.check(turn(), "I'm watching the price of 12 Oak Street, and it's $425,000.") is None
    assert w.check(turn(), "The weather is nice today.") is None


@pytest.mark.parametrize("sentence", [
    "Stopped the timer.", "Okay, I stopped the music.", "I've cancelled the reminder.", "I'll check the weather.",
    "I'm now looking that up.", "The timer has been stopped."])
def test_sentences_about_other_things_are_not_ours_to_judge(w, ctx, sentence):
    """2026-12-01 13:27: 'Stopped the timer.' was held as a false watch claim."""
    add(w)
    assert w.check(turn(), sentence) is None


def test_each_turn_starts_with_nothing_done(w, ctx):
    add(w)
    call(w, "stop_watches", watch_ids=[rows(ctx)[0]["id"]])
    w.before_llm(SimpleNamespace(source="chat"))  # the next turn
    assert w.check(turn(), "I stopped watching it.") == "Sorry, I didn't change any watches."


def test_stopping_several_needs_the_model_to_say_it_was_on_purpose(w, ctx):
    """2026-12-01: "stop watching" with two watches stopped both in 2 of 5 live runs."""
    add(w)
    w.search.page = "9 Elm Road, listed for $300,000."
    add(w, "the price of 9 Elm Road")
    ids = [r["id"] for r in rows(ctx)]
    reply = call(w, "stop_watches", watch_ids=ids)
    assert not isinstance(reply, Said) and "Ask which one" in reply and len(rows(ctx)) == 2
    assert str(call(w, "stop_watches", watch_ids=ids, several_on_purpose=True)) == "Okay, I stopped all 2 watches."
    assert rows(ctx) == []


def test_no_skill_hook_is_overridden_by_accident(w):
    """Live crash 2026-11-30: a method named check() replaced the sentence-check hook (check(turn, sentence))."""
    import inspect
    from voiceloop.base import Skill
    for name in ("commands", "tools", "prompt", "before_llm", "check", "after_turn", "start", "on_wake", "enabled"):
        mine, base = inspect.signature(getattr(Watches, name)), inspect.signature(getattr(Skill, name))
        assert list(mine.parameters) == list(base.parameters), name


# ----- wiring -----
def test_the_tool_names_match_the_ones_the_check_knows(w):
    assert {t.name for t in w.tools()} == set(WATCH_TOOLS)


def test_no_regex_command_takes_a_turn_before_the_model(w):
    assert w.commands(SimpleNamespace(text="stop the watch on Oak Street", source="chat")) is None


@pytest.mark.parametrize("text, about", [
    ("watch the price of 12 Oak Street", True), ("your still watching", True), ("stop both watches", True),
    ("let me know if it changes", True), ("what's the latest on the Hawks game", False),
    ("what is the price of gas today", False)])
def test_pre_search_skips_watch_messages(text, about):
    assert bool(ABOUT_WATCH.search(text)) is about


def test_web_search_does_not_pre_search_when_the_model_says_no(ctx):
    from voiceloop.skills.web_search import WebSearch
    ws = WebSearch(ctx)
    ws.tools = lambda: pytest.fail("pre-search ran")
    turn = SimpleNamespace(think=False, text="watch the price of 12 Oak Street today", tools_used=[],
                           decision={"needs_web": False, "needs_weather": False, "days": 1, "place": ""})
    ws.before_llm(turn)


def test_instructions_point_to_the_watch_tools():
    from voiceloop.core import SYSTEM
    assert "Watches" in SYSTEM and "watch tools" in SYSTEM and "Never say you started" not in SYSTEM
