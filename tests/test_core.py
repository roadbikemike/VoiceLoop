"""Assistant core with a scripted model: routing, tools, streaming, interrupts, logging, notices."""
import threading

import pytest

from conftest import FakeLLM, wait_for, weather_router
from voiceloop.base import Notice, Skill, Tool
from voiceloop.core import Assistant, SentenceSplitter, fit_history
from voiceloop.db import DB


class Echo(Skill):
    """A test skill: a command, a tool, a prompt section and an after-turn hook."""
    name, priority = "echo", 5

    def __init__(self, ctx):
        super().__init__(ctx)
        self.after = []

    def commands(self, turn):
        return "pong" if turn.text == "ping" else None

    def tools(self):
        return [Tool("add", "Add two numbers.", {"type": "object", "properties": {}}, lambda a, b: a + b)]

    def prompt(self):
        return "ECHO-SECTION"

    def after_turn(self, turn, reply):
        self.after.append((turn.text, reply.handled_by))


@pytest.fixture
def make(settings):
    def _make(replies=(), skills=None):
        llm = FakeLLM(replies)
        a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None, skills=[])
        a.skills = skills(a.ctx) if skills else [Echo(a.ctx)]
        a.ctx.skills = {s.name: s for s in a.skills}
        return a, llm
    return _make


def test_command_beats_model(make):
    a, llm = make()
    said = []
    r = a.handle("ping", a.conversation("chat"), on_sentence=said.append)
    assert r.text == "pong" and r.handled_by == "command:echo" and said == ["pong"] and llm.calls == []


def test_model_gets_prompt_tools_and_streams_sentences(make):
    a, llm = make(["Hello there. How are you today?"])
    said, shown = [], []
    r = a.handle("hi", a.conversation("chat"), on_sentence=said.append, on_text=shown.append)
    assert said == ["Hello there.", "How are you today?"]
    assert "".join(shown).strip() == "Hello there. How are you today?"
    messages, tool_names, _ = llm.calls[0]
    assert "ECHO-SECTION" in messages[0]["content"] and tool_names == ["add"]
    assert r.handled_by == "llm" and r.first_word_s is not None


def test_tool_round(make):
    a, llm = make([[("add", {"a": 2, "b": 3})], "It is 5."])
    said = []
    conv = a.conversation("chat")
    r = a.handle("what is 2 plus 3", conv, on_sentence=said.append)
    assert said == ["Let me check.", "It is 5."] and r.tools == ["add"]
    assert any(m["role"] == "tool" and m["content"] == "5" for m in conv.history)


def test_unknown_tool_does_not_crash(make):
    a, _ = make([[("nope", {})], "Sorry."])
    assert a.handle("x", a.conversation("chat")).text.strip() == "Sorry."


def test_interrupt_keeps_partial_answer(make):
    a, _ = make(["one two three four five"])
    cancel, conv = threading.Event(), a.conversation("chat")

    def on_text(piece):
        if piece.startswith("two"):
            cancel.set()

    r = a.handle("count", conv, on_text=on_text, cancel=cancel)
    assert r.interrupted and conv.history[-1]["content"].endswith("[interrupted by the user]")


def test_after_turn_runs_and_turn_is_logged(make):
    a, _ = make(["Fine."])
    conv = a.conversation("headset")
    r = a.handle("how are you", conv)
    assert wait_for(lambda: a.skills[0].after == [("how are you", "llm")])
    a.record(r, wake_score=0.7, stt_s=0.3, to_audio_s=1.9, interrupted_by=None)
    row = a.db.one("SELECT * FROM turns WHERE id = ?", (r.turn_id,))
    assert row["heard"] == "how are you" and row["to_audio_s"] == 1.9 and row["conversation_id"] == conv.id
    conv.close()
    assert a.db.one("SELECT ended_at FROM conversations WHERE id = ?", (conv.id,))["ended_at"]


def test_think_says_filler_first(make):
    a, llm = make(["Answer."])
    said = []
    a.handle("hard one", a.conversation("chat"), think=True, on_sentence=said.append)
    assert said[0] == "Let me think about that." and llm.calls[0][2] is True


def test_notices_go_to_the_right_front_end(make):
    a, _ = make()
    got = {"headset": [], "chat": []}
    a.add_notifier("headset", got["headset"].append)
    a.add_notifier("chat", got["chat"].append)
    a.notify(Notice("done", source="chat"))
    a.notify(Notice("everyone", source="gone-device"))  # unknown source: deliver everywhere
    assert [n.text for n in got["chat"]] == ["done", "everyone"] and [n.text for n in got["headset"]] == ["everyone"]


def test_real_skills_load(settings):
    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=lambda m: None)
    assert [s.name for s in a.skills] == ["timers", "reminders", "radio", "memory", "calendar", "weather", "grounding"]  # web search off: mcp_url ""
    r = a.handle("set a timer for 5 minutes", a.conversation("chat"))
    assert r.handled_by == "command:timers"


def test_sentence_splitter():
    s = SentenceSplitter(first_clause_words=0)
    assert s.feed("Hi. It") == []                     # "Hi." alone is too short to send
    s = SentenceSplitter(first_clause_words=0)
    assert s.feed("The answer is ten. Then") == ["The answer is ten."]
    assert s.feed(" more words") == [] and s.flush() == ["Then more words"]


def test_splitter_waits_for_space_after_a_full_stop():
    s = SentenceSplitter(first_clause_words=0)
    assert s.feed("It is 3.") == []                   # could be "3.5"
    assert s.feed("5 degrees today. ") == ["It is 3.5 degrees today."]


@pytest.mark.parametrize("text,pieces", [
    ("It's on Nov. 30 at the park. ", ["It's on Nov. 30 at the park."]),
    ("Dr. Smith said hi. Then left. ", ["Dr. Smith said hi.", "Then left."]),
    ("Wake at 7 a.m. tomorrow. Okay. ", ["Wake at 7 a.m. tomorrow.", "Okay."]),
    ("Wake at 7 a.m. Then eat. ", ["Wake at 7 a.m.", "Then eat."]),
    ("Fruit, e.g. apples. Yes. ", ["Fruit, e.g. apples.", "Yes."]),
    ("Ohio State vs. Michigan is today. ", ["Ohio State vs. Michigan is today."]),
    ("It is approx. 5 miles. Go. ", ["It is approx. 5 miles.", "Go."]),
])
def test_splitter_does_not_cut_after_abbreviations(text, pieces):
    s = SentenceSplitter(first_clause_words=0)
    assert s.feed(text) + s.flush() == pieces


def test_splitter_waits_after_am_pm_but_not_after_a_plain_sentence():
    s = SentenceSplitter(first_clause_words=0)
    assert s.feed("Up at 7 a.m. ") == []                     # "7 a.m. tomorrow" or "7 a.m. Then"?
    assert s.feed("Then go. ") == ["Up at 7 a.m.", "Then go."]


def test_first_clause_is_spoken_early_then_sentences():
    s = SentenceSplitter(first_clause_words=4)
    assert s.feed("The weather in Portland today is cloudy, with") == ["The weather in Portland today is cloudy,"]
    assert s.feed(" a high of 52, and light wind.") == []        # later commas don't split
    assert s.feed(" Tomorrow is ") == ["with a high of 52, and light wind."]


def test_short_first_clause_is_not_split():
    s = SentenceSplitter(first_clause_words=4)
    assert s.feed("Yes, it will rain ") == []          # "Yes," is too short to sound right alone
    assert s.feed("today. ") == ["Yes, it will rain today."]
    assert SentenceSplitter(4).feed("Prices rose to 1,000 dollars ") == []  # no space after the comma


def test_a_too_short_first_clause_runs_on_to_the_next_break():
    s = SentenceSplitter(first_clause_words=4)
    assert s.feed("Yes, dogs can eat tuna in moderation, but") == ["Yes, dogs can eat tuna in moderation,"]
    assert s.feed(" not too often. Next") == ["but not too often."]


def test_fit_history_drops_old_results_and_turns():
    h = []
    for i in range(12):
        h += [{"role": "user", "content": f"q{i}"}, {"role": "tool", "content": "x" * 6000},
              {"role": "assistant", "content": f"a{i}"}]
    out = fit_history(h, 16000, 10)
    assert out[-3]["content"] == "q11" and out[-2]["content"] == "x" * 6000
    assert all(m["content"] == "(earlier web results omitted)" for m in out[:-3] if m["role"] == "tool")
    assert sum(m["role"] == "user" for m in out) <= 10


def test_weather_followup_fetches_forecast_not_search(make, monkeypatch):
    # Seen 2026-11-28: "How about tomorrow?" after a forecast went to web search (slow, and luckily right).
    from voiceloop.skills import weather, web_search
    asked = []
    monkeypatch.setattr(weather, "get_weather", lambda location, days=1: asked.append((location, days)) or "Sunny.")
    a, llm = make(["It is sunny.", "Sunny tomorrow too.", "Okay."],
                  skills=lambda ctx: [weather.Weather(ctx), web_search.WebSearch(ctx)])
    a.settings.home_city, a.settings.use_tools = "Portland", True
    llm.json_reply = weather_router
    conv = a.conversation("chat")
    a.handle("What's the weather?", conv)
    r = a.handle("How about tomorrow?", conv)
    assert asked == [("Portland", 1), ("Portland", 2)] and r.tools == ["get_weather"]
    a.handle("Tell me a joke.", conv)
    a.handle("How about tomorrow?", a.conversation("chat"))   # new conversation: no forecast before it
    assert len(asked) == 2


def test_search_is_dated_and_asks_for_the_result():
    # Seen 2026-11-28: "who won the game today?" found only previews written before kickoff and the model said
    # the game hadn't been played. The dated "final score" query found the result.
    import datetime as dt
    from voiceloop.skills.web_search import search_args
    now = dt.datetime(2026, 11, 28, 16, 24).timestamp()
    a = search_args("Who won the Hawks-Eagles game today?", now)
    assert a["search_queries"] == ["Who won the Hawks-Eagles game today?",
                                   "Who won the Hawks-Eagles game November 28, 2026? final score result"]
    assert "Saturday, November 28, 2026 at 4:24 PM" in a["objective"]
    assert search_args("What happened last night in the news?", now)["search_queries"][1] == \
        "What happened November 27, 2026 in the news?"
    assert search_args("What's the latest on the Mars mission?", now)["search_queries"][1] == \
        "What's the latest on the Mars mission? November 28, 2026"


def test_condense_puts_newest_results_first():
    # Seen 2026-11-28: ESPN's "45-0 Final" (dated today) was the 10th result, after undated schedule pages
    # still showing the previous game; trimming kept only the first ones and the model said the game wasn't played.
    import datetime as dt
    import json as _json
    from voiceloop.skills.web_search import condense
    old = [{"title": f"Schedule page {i}", "publish_date": None, "excerpts": ["Last game: lost to the Bears " * 40]}
           for i in range(9)]
    final = {"title": "Hawks 45-0 Eagles Final Score", "publish_date": "2026-11-28", "excerpts": ["Final"]}
    week = {"title": "Preview", "publish_date": "2026-11-25", "excerpts": ["Kickoff at noon"]}
    text = condense(_json.dumps({"results": old + [week, final]}), 3000, dt.date(2026, 11, 28))
    assert text.index("45-0") < text.index("Preview") < text.index("Schedule page")
    assert "(published today)" in text and "(published 3 days ago)" in text
    assert "(no date, may be out of date)" in text


class Claims(Skill):
    """A check that flags "Done." unless the 'act' tool ran this turn."""
    name = "claims"

    def tools(self):
        return [Tool("act", "do it", {"type": "object", "properties": {}}, lambda: "done", filler=False)]

    def check(self, turn, sentence):
        return None if "act" in turn.tools_used else ("Sorry, I didn't do that." if "Done" in sentence else None)


def _claims_assistant(tmp_path, replies):
    from voiceloop.config import Settings
    s = Settings(db_path=str(tmp_path / "c.db"), mcp_url="", use_tools=True)
    a = Assistant(s, db=DB(s.db_path), llm=FakeLLM(replies), log=lambda m: None, skills=[])
    a.skills = [Claims(a.ctx)]
    return a


def test_claim_then_tool_in_the_same_answer_is_said(tmp_path):  # trap 2026-11-30: "Playing Dance FM." + radio_play
    a = _claims_assistant(tmp_path, [("Done.", [("act", {})]), "All set."])
    said = []
    r = a.handle("do it", a.conversation("chat"), on_sentence=said.append)
    assert said == ["Done.", "All set."] and "Sorry" not in r.text


def test_claim_without_the_tool_gets_one_retry_then_is_replaced(tmp_path):
    a = _claims_assistant(tmp_path, ["Done. Anything else?", "Done."])
    said = []
    r = a.handle("do it", a.conversation("chat"), on_sentence=said.append)
    assert said == ["Sorry, I didn't do that."] and r.text == "Sorry, I didn't do that."
    retry = a.llm.calls[1][0][-1]
    assert retry["role"] == "system" and "'Done.'" in retry["content"] and "called no tool" in retry["content"]


def test_retry_that_calls_the_tool_is_said(tmp_path):  # trap 2026-11-30: "Turning the music up." with no call
    a = _claims_assistant(tmp_path, ["Done.", [("act", {})], "Done."])
    said = []
    r = a.handle("do it", a.conversation("chat"), on_sentence=said.append)
    assert said == ["Done."] and r.tools == ["act"]



def test_said_tool_result_is_the_reply(tmp_path):  # live 2026-11-30: "I'm playing Grateful Dead Radio -" misfired
    from voiceloop.base import Said
    a = _claims_assistant(tmp_path, [("Here's some Grateful Dead for you.", [("act", {})]), "Never said."])
    a.skills[0].tools = lambda: [Tool("act", "do it", {"type": "object", "properties": {}},
                                      lambda: Said("Playing Grateful Dead Radio - WGDR."), filler=False)]
    a.skills[0].check = lambda turn, sentence: "flagged" if "Here's" in sentence and not turn.tools_used else None
    said = []
    r = a.handle("play grateful dead", a.conversation("chat"), on_sentence=said.append)
    assert said == ["Playing Grateful Dead Radio - WGDR."] and r.text == "Playing Grateful Dead Radio - WGDR."
    assert len(a.llm.calls) == 1  # the model was not asked to word it


def test_prompt_sections_that_change_go_last(settings):
    """Ollama reuses an unchanged prompt start: a section that changes often placed early made Ollama re-read the
    whole prompt (one new memory fact: 4.6 s instead of 0.6 s, 2026-12-07)."""
    from voiceloop.base import Skill

    def skill(name, text, changes):
        cls = type(name, (Skill,), {"name": name, "prompt_changes": changes, "prompt": lambda self: text})
        return cls(None)

    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=lambda m: None,
                  skills=[skill("music", "MUSIC", 4), skill("fixed", "FIXED", 0), skill("notes", "NOTES", 2)])
    p = a.system_prompt()
    assert p.index("FIXED") < p.index("NOTES") < p.index("MUSIC") < p.index("Right now it is")


def test_a_before_llm_reply_ends_the_turn_without_the_model(settings):
    from voiceloop.base import Skill

    class Acts(Skill):
        name = "acts"

        def before_llm(self, turn):
            return "Done."

    llm = FakeLLM(["The model should not be asked."])
    a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None, skills=[Acts(None)])
    said = []
    r = a.handle("up.", a.conversation("t"), on_sentence=said.append)
    assert (r.text, r.handled_by, said) == ("Done.", "command:acts", ["Done."])
    assert not getattr(llm, "calls", [])


def test_events_and_turn_timing(tmp_path):
    from voiceloop.db import DB
    from voiceloop.core import Assistant
    a = Assistant.__new__(Assistant)
    import queue, threading
    a.db = DB(str(tmp_path / "t.db"))
    a._events, a._events_lock, a._events_thread = queue.Queue(maxsize=1000), threading.Lock(), None
    a.event("wake_no_speech", None, "", "speaker")
    a.event("error", 1.5, "boom", "speaker")
    a.flush_events()
    rows = a.db.query("SELECT kind, value, detail, source FROM events ORDER BY id")
    assert [r["kind"] for r in rows] == ["wake_no_speech", "error"]
    assert rows[1]["value"] == 1.5 and rows[1]["source"] == "speaker"
    cols = {r["name"] for r in a.db.query("PRAGMA table_info(turns)")}
    assert {"llm_s", "tool_s", "rounds", "level", "noise", "confidence", "voiced_s"} <= cols


def test_event_never_raises_when_db_is_closed(tmp_path):
    from voiceloop.db import DB
    from voiceloop.core import Assistant
    import queue, threading
    a = Assistant.__new__(Assistant)
    a.db = DB(str(tmp_path / "t.db"))
    a._events, a._events_lock, a._events_thread = queue.Queue(maxsize=1000), threading.Lock(), None
    a.db.close()
    a.event("error", None, "x")
    a.flush_events()  # dropped silently


def test_turn_records_model_and_tool_time(make):
    a, llm = make([[("add", {"a": 2, "b": 3})], "It is 5."])
    r = a.handle("what is 2 plus 3", a.conversation("chat"))
    row = a.db.one("SELECT llm_s, tool_s, rounds FROM turns WHERE id = ?", (r.turn_id,))
    assert row["rounds"] == 2 and row["llm_s"] >= 0 and row["tool_s"] >= 0
    a2, _ = make(["hello"])
    r2 = a2.handle("hi", a2.conversation("chat"))
    assert a2.db.one("SELECT rounds FROM turns WHERE id = ?", (r2.turn_id,))["rounds"] == 1
