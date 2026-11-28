"""End to end through the real core, model, tools and skills (needs Ollama and the internet): pytest --live"""
import pytest

from conftest import wait_for
from voiceloop.core import Assistant
from voiceloop.db import DB


@pytest.fixture
def assistant(settings, live_model):
    settings.model = live_model
    settings.mcp_url = "https://search.parallel.ai/mcp"
    a = Assistant(settings, db=DB(settings.db_path), log=lambda m: None)
    a.start()
    return a


@pytest.mark.live
def test_weather_uses_the_tool(assistant):
    r = assistant.handle("What's the weather in Portland, Oregon today?", assistant.conversation("chat"))
    assert "get_weather" in r.tools and r.text


@pytest.mark.live
def test_current_question_searches_first(assistant):
    r = assistant.handle("What is the latest news about NASA?", assistant.conversation("chat"))
    assert "web_search" in r.tools and r.text


@pytest.mark.live
def test_memory_across_conversations(assistant):
    conv = assistant.conversation("chat")
    r = assistant.handle("Can you note that I have a son named Leo, a daughter named...", conv)
    assert r.handled_by == "command:memory"
    assistant.handle("Maya.", conv)
    mem = assistant.ctx.skills["memory"]
    assert wait_for(lambda: any("Maya" in f["text"] for f in mem.facts()), timeout=60)
    r = assistant.handle("What are my kids' names?", assistant.conversation("chat"))
    assert "leo" in r.text.lower() and "maya" in r.text.lower()


@pytest.mark.live
def test_timer_set_and_list(assistant):
    conv = assistant.conversation("chat")
    assert assistant.handle("set a pasta timer for 8 minutes", conv).handled_by == "command:timers"
    assert "pasta timer" in assistant.handle("what timers do I have", conv).text


@pytest.mark.live
def test_reminder_through_the_core(assistant):
    conv = assistant.conversation("chat")
    r = assistant.handle("remind me in 20 minutes to check the oven", conv)
    assert r.handled_by == "command:reminders" and "check the oven" in r.text
    r = assistant.handle("Can you set reminders?", assistant.conversation("chat"))
    assert "yes" in r.text.lower() or "remind" in r.text.lower(), r.text
