"""A figure with a unit must come from the conversation (trap 2026-12-02: "west at 15 mph" with no source)."""
from conftest import FakeLLM
from voiceloop.core import Assistant
from voiceloop.db import DB
from voiceloop.skills.weather import compass

WEATHER = "Portland, Oregon. Now: 52F (feels 48F), overcast, wind 7 mph from the north-west, gusts 12 mph, humidity 80%."


def ask(settings, replies, prior_tool=True):
    llm = FakeLLM(replies)
    a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None)
    conv = a.conversation("chat")
    if prior_tool:
        conv.history += [{"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_weather", "arguments": {}}}]},
                         {"role": "tool", "tool_name": "get_weather", "content": WEATHER}]
    return a.handle("which direction?", conv), llm


def test_invented_figure_is_retried_then_honest(settings):
    r, llm = ask(settings, ["The wind is from the west at 15 mph.", "I don't have that."])
    assert r.text.strip() == "I don't have that." and len(llm.calls) == 2


def test_still_invented_after_retry_is_replaced(settings):
    r, _ = ask(settings, ["It is 15 mph from the west.", "It is 15 mph from the west."])
    assert r.text.strip() == "I don't have that figure."


def test_figures_from_the_data_pass(settings):
    for reply in ("It is 7 mph from the north-west.", "Wind is 7 miles per hour, gusting to 12 mph.",
                  "Fifty-two degrees.", "Humidity is 80%, and it is 52 degrees Fahrenheit."):
        r, llm = ask(settings, [reply])
        assert r.text.strip() == reply and len(llm.calls) == 1, reply


def test_no_prior_lookup_means_no_check(settings):
    r, _ = ask(settings, ["Water boils at 212 degrees Fahrenheit."], prior_tool=False)
    assert r.text.strip() == "Water boils at 212 degrees Fahrenheit."


def test_compass():
    assert [compass(d) for d in (0, 45, 90, 180, 270, 315, 350)] == [
        "north", "north-east", "east", "south", "west", "north-west", "north"]


# ---- the model decides when a message needs the weather (replaced a word list; tools/weather_router_test.py)
def test_router_asks_the_model_with_the_conversation(settings):
    from voiceloop.skills import _route
    seen = []
    llm = FakeLLM(json_reply=lambda p: seen.append(p) or {"needs_weather": True, "days": 2, "place": "", "needs_web": False})
    history = [{"role": "user", "content": "what's the weather"}, {"role": "tool", "content": "SECRET TOOL TEXT"},
               {"role": "assistant", "content": "Cloudy and 47."}]
    d = _route.ask(llm, history, "what about tomorrow morning")
    assert d["needs_weather"] and d["days"] == 2 and not d["needs_web"]
    assert "Cloudy and 47." in seen[0] and "SECRET TOOL TEXT" not in seen[0] and "tomorrow morning" in seen[0]


def test_router_says_no(settings):
    from voiceloop.skills import _route
    llm = FakeLLM(json_reply={"needs_weather": False, "days": 1, "place": "", "needs_web": False})
    d = _route.ask(llm, [], "set a timer")
    assert not d["needs_weather"] and not d["needs_web"]


def test_weather_is_fetched_when_the_model_says_so(settings, monkeypatch):
    from voiceloop.skills import weather
    settings.use_tools, settings.home_city = True, "Portland, Oregon"
    fetched = []
    monkeypatch.setattr(weather, "get_weather", lambda location, days=1: fetched.append((location, days)) or "Clear, 50F.")
    llm = FakeLLM(["It is clear."], json_reply={"needs_weather": True, "days": 2, "place": "", "needs_web": False})
    a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None)
    r = a.handle("good time to ride my bike tomorrow?", a.conversation("chat"))
    assert fetched == [("Portland, Oregon", 2)] and "get_weather" in r.tools


def test_no_fetch_when_the_model_says_no(settings, monkeypatch):
    from voiceloop.skills import weather
    settings.use_tools, settings.home_city = True, "Portland, Oregon"
    monkeypatch.setattr(weather, "get_weather", lambda *a, **k: 1 / 0)
    llm = FakeLLM(["Paris."], json_reply={"needs_weather": False, "days": 1, "place": "", "needs_web": False})
    a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None)
    assert "get_weather" not in a.handle("capital of France?", a.conversation("chat")).tools


def test_a_router_failure_does_not_break_the_turn(settings):
    settings.use_tools = True

    class Broken(FakeLLM):
        def json(self, *a, **k):
            raise OSError("ollama down")
    a = Assistant(settings, db=DB(settings.db_path), llm=Broken(["Hello."]), log=lambda m: None)
    assert a.handle("hello there", a.conversation("chat")).text.strip() == "Hello."


def test_one_decision_is_shared_by_weather_and_search(settings, monkeypatch):
    from voiceloop.skills import weather
    settings.use_tools, settings.home_city = True, "Portland, Oregon"
    monkeypatch.setattr(weather, "get_weather", lambda location, days=1: "Clear, 50F.")
    llm = FakeLLM(["Fine."], json_reply=lambda p: {"needs_weather": True, "days": 1, "place": "", "needs_web": False})
    calls = []
    inner = llm.json
    llm.json = lambda *a, **k: calls.append(1) or inner(*a, **k)
    a = Assistant(settings, db=DB(settings.db_path), llm=llm, log=lambda m: None)
    a.handle("should I wear a jacket", a.conversation("chat"))
    assert len(calls) == 1  # weather and web search asked once between them
