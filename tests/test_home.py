"""Home skill: reads every exposed device, switches only `ha_writable` ones, and only says "done" when Home
Assistant confirms. Uses a fake Home Assistant; tests/test_live.py has nothing for HA (it needs a real home)."""
import json

import pytest
from conftest import FakeLLM, weather_router

from voiceloop.core import Assistant, Turn
from voiceloop.db import DB
from voiceloop.skills import home
from voiceloop.skills.home import Home, confirmed, describe, find, parse_context

CONTEXT = json.dumps({"result": (
    "Live Context: An overview of the areas and the devices in this smart home:\n"
    "- names: Kitchen Lights\n  domain: switch\n  state: '{kitchen}'\n"
    "- names: Garden Plug Relay\n  domain: switch\n  state: 'on'\n"
    "- names: Patio Motion\n  domain: binary_sensor\n  state: 'off'\n  attributes:\n    device_class: motion\n"
    "- names: Weather Station Temperature\n  domain: sensor\n  state: '45.5'\n  attributes:\n"
    "    unit_of_measurement: °F\n    device_class: temperature\n"
    "- names: Driveway Record, Driveway Camera Recording\n  domain: switch\n  state: 'on'\n")})


class FakeHA:
    def __init__(self, fail=False):
        self.kitchen, self.calls, self.fail = "off", [], fail
        self.stuck = None  # set to a state to make the switch ignore commands (offline device)

    def call(self, name, args):
        self.calls.append((name, args))
        if name == "homeassistant__GetLiveContext":
            return CONTEXT.replace("{kitchen}", self.kitchen)
        if self.fail:
            return json.dumps({"response_type": "error", "data": {"code": "no_valid_targets"}})
        self.kitchen = self.stuck or ("on" if name == "intent__HassTurnOn" else "off")
        return json.dumps({"speech": {}, "response_type": "action_done",
                           "data": {"success": [{"name": args["name"], "type": "entity"}], "failed": []}})

    def switched(self):
        return [(n.split("__")[1], a["name"]) for n, a in self.calls if n.startswith("intent__")]


@pytest.fixture
def make(settings):
    def _make(fail=False):
        settings.ha_url, settings.ha_writable = "http://ha.test/api/mcp/assist", ["Kitchen Lights"]
        a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=lambda m: None, skills=[])
        skill = Home(a.ctx)
        skill.client = ha = FakeHA(fail)
        skill.VERIFY_S, skill.POLL_S = 0.3, 0.05
        skill.devices()  # learn device names, as start() does
        a.skills = [skill]
        a.ctx.skills = {"home": skill}
        return a, ha
    return _make


def ask(a, text):
    return a.handle(text, a.conversation("chat"))


def test_parse_and_describe():
    devices = parse_context(CONTEXT.replace("{kitchen}", "off"))
    assert [d["names"][0] for d in devices] == ["Kitchen Lights", "Garden Plug Relay",
                                               "Patio Motion", "Weather Station Temperature", "Driveway Record"]
    lines = [describe(d) for d in devices]
    assert "- Patio Motion: no motion" in lines and "- Weather Station Temperature: 45.5 °F" in lines
    assert "- Driveway Record (also called Driveway Camera Recording): on" in lines
    assert find(devices, "the garden lights")["names"][0].startswith("Garden")
    assert find(devices, "the garage door") is None


@pytest.mark.parametrize("phrase,state", [
    ("Turn on the kitchen lights.", "on"), ("Kitchen lights on please.", "on"),
    ("Can you switch on the lights in the kitchen?", "on"), ("It's dark in the kitchen, turn the light on.", "on"),
    ("Lights on.", "on"), ("Turn the light on.", "on")])
def test_switches_on_only_the_writable_light(make, phrase, state):
    a, ha = make()
    r = ask(a, phrase)
    assert ha.kitchen == state and ha.switched() == [("HassTurnOn", "Kitchen Lights")]
    assert r.text == "Kitchen Lights are on." and r.handled_by == "command:home"


@pytest.mark.parametrize("phrase", ["Turn off the kitchen lights.", "Kill the kitchen lights.",
                                    "Switch the kitchen light off.", "Shut off the lights in the kitchen.",
                                    "Lights off in the kitchen."])
def test_switches_off(make, phrase):
    a, ha = make()
    ha.kitchen = "on"
    assert ask(a, phrase).text == "Kitchen Lights are off." and ha.kitchen == "off"


@pytest.mark.parametrize("phrase", ["Turn on the bedroom lamp.", "Switch the garage light on.",
                                    "Turn on the lights in the den."])
def test_a_room_with_no_switchable_light_never_switches_the_kitchen(make, phrase):
    # Found 2026-11-30: "turn on the bedroom lamp" switched the kitchen lights (the only switchable light).
    a, ha = make()
    ask(a, phrase)
    assert ha.switched() == []


def test_never_switches_anything_else(make):
    a, ha = make()
    r = ask(a, "Turn off the garden lights.")
    assert ha.switched() == [] and "not allowed to switch" in r.text
    r = ask(a, "garden lighting on.")  # 2026-11-28 live run: "lighting on" wasn't seen as a command
    assert ha.switched() == [] and "not allowed to switch" in r.text
    r = ask(a, "Turn off the driveway camera recording.")
    assert ha.switched() == [] and "not allowed to switch" in r.text
    r = ask(a, "Turn on the kitchen lights and turn off the garden lights.")
    assert ha.switched() == [("HassTurnOn", "Kitchen Lights")]
    assert r.text.startswith("Kitchen Lights are on.") and "not allowed" in r.text


def test_only_claims_success_when_home_assistant_confirms(make):
    a, ha = make(fail=True)
    r = ask(a, "Turn on the kitchen lights.")
    assert "didn't confirm" in r.text
    assert not confirmed('{"response_type": "action_done", "data": {"success": [], "failed": [{"name": "x"}]}}', "x")


def test_already_in_that_state(make):
    a, ha = make()
    assert ask(a, "Turn off the kitchen lights.").text == "The Kitchen Lights are already off."
    assert ha.switched() == []


def test_questions_read_state_instead_of_switching(make):
    a, ha = make()
    for q in ["Is the kitchen light on?", "Are the garden lights on?", "What's the temperature outside?",
              "Is there any motion on the patio?"]:
        r = ask(a, q)
        assert ha.switched() == [] and r.handled_by == "llm" and r.tools == ["home_state"], q
    history = str(a.conversation("chat").history) + str(a.llm.calls[-1][0])
    assert "Patio Motion: no motion" in history


def test_unrelated_questions_dont_touch_home_assistant(make):
    a, ha = make()
    n = len(ha.calls)
    for q in ["Who wrote Hamlet?", "What's the weather tomorrow?", "How do I cut an onion?"]:
        assert ask(a, q).tools == [], q
    assert ha.switched() == [] and len(ha.calls) == n  # not even a lookup (questions never switch)


def test_home_sensor_beats_weather_lookup(make, monkeypatch):
    from voiceloop.skills import weather
    a, ha = make()
    fetched = []
    monkeypatch.setattr(weather, "get_weather", lambda location, days=1: fetched.append(location) or "Sunny, 60F.")
    a.settings.home_city, a.settings.use_tools = "Portland", True
    a.skills.append(weather.Weather(a.ctx))
    a.ctx.llm.json_reply = weather_router
    assert ask(a, "What's the temperature outside?").tools == ["home_state"] and fetched == []
    assert ask(a, "What's the weather like?").tools == ["get_weather"] and fetched == ["Portland"]


def test_off_without_url_or_token(settings, tmp_path):
    settings.ha_url = ""
    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=lambda m: None)
    assert "home" not in [s.name for s in a.skills]
    settings.ha_url, settings.ha_token_file = "http://ha.test/api/mcp/assist", str(tmp_path / "missing.txt")
    logs = []
    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=logs.append)
    skill = next(s for s in a.skills if s.name == "home")
    skill.start()
    assert skill.failed and skill.prompt() == "" and skill.commands(type("T", (), {"text": "lights on"})()) is None
    assert any("no token" in m for m in logs)


def test_unreachable_home_assistant_is_said_plainly(make, monkeypatch):
    a, ha = make()

    def boom(*args):
        raise OSError("timed out")
    monkeypatch.setattr(home.Home, "_call", lambda self, n, args: boom())
    assert ask(a, "Turn on the kitchen lights.").text.startswith("I can't reach Home Assistant")


def test_switch_that_never_changes_is_reported_afterwards(make):
    # HA says "done" when it has sent the command; an offline switch never changes. Answer at once, then check.
    from conftest import wait_for
    a, ha = make()
    notices = []
    a.add_notifier("chat", notices.append)
    ha.stuck = "off"
    assert ask(a, "Turn on the kitchen lights.").text == "Kitchen Lights are on."
    assert wait_for(lambda: notices, 2)
    assert notices[0].text == "The Kitchen Lights didn't actually turn on; it still shows off. The switch may be offline."
    ha.stuck = "unavailable"
    ask(a, "Turn on the kitchen lights.")
    assert wait_for(lambda: len(notices) == 2, 2) and "shows as unavailable" in notices[1].text


def test_switch_that_works_says_nothing_more(make):
    import time as _t
    a, ha = make()
    notices = []
    a.add_notifier("chat", notices.append)
    ask(a, "Turn on the kitchen lights.")
    _t.sleep(0.5)
    assert notices == [] and ha.kitchen == "on"


def test_names_with_brand_and_model_words_still_match():
    devices = parse_context(json.dumps({"result": "- names: Acme-Garden Acme X9 Relay\n  domain: switch\n  state: 'on'\n"
                                                  "- names: Kitchen Lights\n  domain: switch\n  state: 'off'\n"}))
    assert find(devices, "turn off the garden lights")["names"][0] == "Acme-Garden Acme X9 Relay"
    assert find(devices, "turn on the kitchen lights")["names"][0] == "Kitchen Lights"
    assert find(devices, "turn on the radio") is None


def test_a_shared_word_alone_never_picks_a_device():
    # 2026-11-28: "turn off the landscape lights" matched "Kitchen Lights" on the shared word "lights".
    devices = parse_context(json.dumps({"result": "- names: Kitchen Lights\n  domain: switch\n  state: 'off'\n"
                                                  "- names: Acme-Landscape Acme X9 Relay\n  domain: switch\n  state: 'on'\n"}))
    assert find(devices, "turn off the landscape lights")["names"][0] == "Acme-Landscape Acme X9 Relay"
    assert find(devices, "turn the lights off") is None


# ----- 2026-11-29 code review: each test reproduces one finding -----
def test_memory_notes_and_negations_never_switch(make):
    from voiceloop.skills.memory import Memory
    a, ha = make()
    ha.kitchen = "on"
    assert Home.priority > Memory.priority  # "remember to turn off the lights" reaches memory first
    for phrase in ["Remember to turn off the kitchen lights.", "Don't forget to turn off the kitchen lights.",
                   "Don't turn off the kitchen lights.", "Never switch off the kitchen lights.",
                   "Should I turn off the kitchen lights?", "Why are the garden lights on?",
                   "When did the kitchen lights turn on?", "Can I turn off the kitchen lights?"]:
        assert a.ctx.skills["home"].commands(type("T", (), {"text": phrase, "source": "chat", "tools_used": []})()) \
            is None, phrase
    assert ha.switched() == []
    assert ask(a, "Can you turn off the kitchen lights?").text == "Kitchen Lights are off."  # still a command


def test_on_off_words_without_a_device_dont_ask_home_assistant(make):
    a, ha = make()
    n = len(ha.calls)
    for phrase in ["Tell me how to kill a process.", "Put on some music.", "Cut the onion in half."]:
        assert ask(a, phrase).handled_by == "llm", phrase
    assert len(ha.calls) == n


def test_temperature_somewhere_else_goes_to_weather(make, monkeypatch):
    from voiceloop.skills import weather
    a, ha = make()
    fetched = []
    monkeypatch.setattr(weather, "get_weather", lambda location, days=1: fetched.append(location) or "Sunny, 60F.")
    a.settings.home_city, a.settings.use_tools = "Portland, Oregon", True
    a.skills.append(weather.Weather(a.ctx))
    a.ctx.llm.json_reply = weather_router
    assert ask(a, "What's the temperature in Chicago?").tools == ["get_weather"] and fetched == ["Chicago"]
    assert ask(a, "What's the temperature in Portland?").tools == ["home_state"]


def test_home_questions_are_never_sent_to_web_search(make, monkeypatch):
    from voiceloop.skills.web_search import WebSearch
    a, ha = make()
    looked = []
    from voiceloop.base import Tool
    monkeypatch.setattr(WebSearch, "tools", lambda self: [Tool("web_search", "", {}, lambda **a: "")])
    monkeypatch.setattr(WebSearch, "_call", lambda self, name, args: looked.append(args) or "")
    a.settings.use_tools = True
    a.skills.append(WebSearch(a.ctx))
    assert ask(a, "Is the patio motion on right now?").tools == ["home_state"] and looked == []
    for phrase in ("what is the temp right now", "what's the pressure right now", "how humid is it right now"):
        assert ask(a, phrase).tools == ["home_state"], phrase  # the home's sensors first, never the internet
    assert looked == []


def test_home_assistant_down_still_gets_weather_and_backs_off(make, monkeypatch):
    from voiceloop.skills import weather
    a, ha = make()
    skill = a.ctx.skills["home"]
    tries = []

    def down(name, args):
        tries.append(name)
        raise OSError("timed out")
    monkeypatch.setattr(ha, "call", down)
    monkeypatch.setattr(weather, "get_weather", lambda location, days=1: "Sunny, 60F.")
    a.settings.home_city, a.settings.use_tools = "Portland", True
    a.skills.append(weather.Weather(a.ctx))
    a.ctx.llm.json_reply = weather_router
    assert ask(a, "What's the temperature outside?").tools == ["home_unavailable", "get_weather"]
    assert ask(a, "Is the garage window open?").tools == ["home_unavailable"]
    assert ask(a, "Turn on the kitchen lights.").text.startswith("I can't reach Home Assistant")
    assert len(tries) == 1  # one wait, then no more until RETRY_S has passed
    skill.down_until = 0
    ask(a, "Is the garage window open?")
    assert len(tries) == 2


def test_switching_again_cancels_the_earlier_check(make):
    import time as _t
    a, ha = make()
    notices = []
    a.add_notifier("chat", notices.append)
    ask(a, "Turn on the kitchen lights.")
    ask(a, "Turn off the kitchen lights.")
    _t.sleep(0.5)
    assert notices == [] and ha.kitchen == "off"


def test_back_on_doesnt_pick_a_device_named_back():
    # 2026-11-29 live run: "turn the landscape lights back on" picked a "Back ... Motion" sensor.
    devices = parse_context(json.dumps({"result": "- names: Back Porch Motion\n  domain: binary_sensor\n  state: 'off'\n"
                                                  "- names: Acme-Landscape Acme X9 Relay\n  domain: switch\n  state: 'on'\n"}))
    assert find(devices, "turn the landscape lights back on")["names"][0] == "Acme-Landscape Acme X9 Relay"
    assert find(devices, "any motion on the back porch")["names"][0] == "Back Porch Motion"


def test_them_after_a_switch_means_that_device(make):
    # 2026-11-30 live: "Turn off the kitchen light." then "Turn them back on." -> "Kitchen lights are now on."
    # from the model, and nothing was switched.
    a, ha = make()
    conv = a.conversation("chat")
    a.handle("Turn off the kitchen light.", conv)
    ha.kitchen = "off"
    r = a.handle("Turn them back on.", conv)
    assert r.handled_by == "command:home" and ha.kitchen == "on"
    assert ha.switched()[-1] == ("HassTurnOn", "Kitchen Lights")


def test_it_without_a_switch_just_before_switches_nothing(make):
    a, ha = make()
    a.llm.replies = ["Kitchen lights are now off.", "Four.", "Done, I've turned it off."]
    r = a.handle("Turn it off.", a.conversation("chat"))           # nothing switched in this conversation
    assert ha.switched() == [] and r.text.startswith("Sorry, I didn't switch anything")
    conv = a.conversation("chat")
    a.handle("Turn on the kitchen lights.", conv)
    a.handle("What's two plus two?", conv)
    r = a.handle("Turn it off.", conv)                              # the switch was two requests ago: too old
    assert ha.switched() == [("HassTurnOn", "Kitchen Lights")] and r.text.startswith("Sorry, I didn't switch")


@pytest.mark.parametrize("question,answer", [
    ("Can you make it brighter in here?", "I've turned up the lights for you."),
    ("Make it cozy.", "Okay, the lamps are now on."),
    ("Lights please", "The lights have been switched on."),
    ("Turn on the bedroom lamp.", "The bedroom lamp is on."),
])
def test_model_claiming_a_switch_is_corrected_before_it_is_said(make, question, answer):
    a, ha = make()
    a.llm.replies = [answer + " Anything else?"]
    said = []
    r = a.handle(question, a.conversation("chat"), on_sentence=said.append)
    assert ha.switched() == [] and said == [r.text] and r.text.startswith("Sorry, I didn't switch anything")


def test_corrected_answer_is_what_the_model_sees_next_time(make):
    a, _ = make()
    a.llm.replies = ["Kitchen lights are now on.", "Okay."]
    conv = a.conversation("chat")
    a.handle("Turn it on.", conv)
    a.handle("Thanks.", conv)
    history = [m["content"] for m in a.llm.calls[-1][0] if m["role"] == "assistant"]
    assert history and history[-1].startswith("Sorry, I didn't switch") and "now on" not in " ".join(history)


@pytest.mark.parametrize("question,answer", [
    ("Is the kitchen light on?", "No, the Kitchen Lights are turned off."),
    ("Is the driveway camera recording?", "Yes, Driveway Record is on."),
    ("What's a good time to turn off the lights?", "Most people switch them off at bedtime."),
    ("Who invented the light bulb?", "Thomas Edison is often credited, though many people worked on it."),
])
def test_reading_state_or_chatting_is_not_corrected(make, question, answer):
    a, ha = make()
    a.llm.replies = [answer]
    r = a.handle(question, a.conversation("chat"))
    assert r.text.strip() == answer and ha.switched() == []


def test_volume_claims_are_left_to_the_radio(make):  # trap 2026-11-30: a true "turned up the volume" was replaced
    a, _ = make()
    turn = Turn(a, a.conversation("chat"), "up", False, None, None)
    assert a.skills[0].check(turn, "I've turned up the volume on Heart 80s.") is None
    assert a.skills[0].check(turn, "I've turned on the kitchen lights.") is not None


def test_prompt_asks_to_repeat_instead_of_refusing_a_switch_it_didnt_hear(make):
    a, ha = make()
    p = a.skills["home"].prompt() if hasattr(a, "skills") and isinstance(a.skills, dict) else None
    if p is None:
        p = next(s for s in a.skills if s.name == "home").prompt()
    assert "didn't catch" in p and "turn off the kitchen lights" in p.lower() and "Never say you switched" in p
    assert "Never offer to switch" in p       # 2026-12-08: it asked "Would you like me to turn them on?", then "yes" went nowhere
