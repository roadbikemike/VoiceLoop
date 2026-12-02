"""Web search when it fails: the model is told plainly, search is retried later, nothing waits on a dead service.
2026-11-29 live: after a rate-limit error the model said it would search, then called the weather tool."""
import json

import pytest
from conftest import FakeLLM, weather_router

from voiceloop.core import Assistant
from voiceloop.db import DB
from voiceloop.mcp_client import MCPError, ToolError
from voiceloop.skills import web_search
from voiceloop.skills.web_search import FAILED, PROMPT, UNAVAILABLE, WebSearch


class FakeMCP:
    up, error, made = True, None, 0

    def __init__(self, url, timeout=20, token=None):
        FakeMCP.made += 1
        if not FakeMCP.up:
            raise ConnectionError("no route to host")

    def list_tools(self):
        return [{"name": "web_search", "inputSchema": {"type": "object", "properties": {}}}]

    def call(self, name, args):
        if FakeMCP.error:
            raise FakeMCP.error
        return json.dumps({"results": [{"title": "Final", "publish_date": "2026-11-28", "url": "u",
                                        "excerpts": ["Hawks 27, Eagles 9 (final)"]}]})


@pytest.fixture
def make(settings, monkeypatch):
    FakeMCP.up, FakeMCP.error, FakeMCP.made = True, None, 0
    monkeypatch.setattr(web_search, "MCPClient", FakeMCP)
    settings.mcp_url, settings.use_tools = "https://search.test/mcp", True

    def _make(replies=()):
        a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(list(replies), json_reply=weather_router),
                      log=lambda m: None, skills=[])
        skill = WebSearch(a.ctx)
        a.skills, a.ctx.skills = [skill], {"web_search": skill}
        return a, skill
    return _make


def test_unreachable_at_start_is_tried_again_later_not_never(make):
    FakeMCP.up = False
    a, s = make()
    assert s.tools() == [] and s.prompt() == UNAVAILABLE
    assert s.tools() == [] and FakeMCP.made == 1          # no new attempt (and wait) on every question
    FakeMCP.up, s.down_until = True, 0                    # 5 minutes later
    assert [t.name for t in s.tools()] == ["web_search"] and s.prompt() == PROMPT


def test_current_question_while_down_tells_the_model_it_failed(make):
    FakeMCP.up = False
    a, s = make(["I couldn't check right now."])
    r = a.handle("Who won the game today?", a.conversation("chat"))
    messages, tools, _ = a.llm.calls[0]
    assert tools == [] and UNAVAILABLE in messages[0]["content"]
    assert any(m["role"] == "tool" and m["content"].startswith("SEARCH FAILED") for m in messages)


def test_rate_limit_is_reported_and_turns_search_off_for_a_while(make):
    a, s = make(["Let me look.", "I couldn't check right now."])
    FakeMCP.error = MCPError("tools/call: HTTP 429: rate limited", 429)
    a.llm.replies = [[("web_search", {"objective": "x"})], "I couldn't check right now."]
    a.handle("What is the capital of Peru?", a.conversation("chat"))  # no automatic search first
    second = a.llm.calls[1][0]
    assert second[-1]["role"] == "tool" and second[-1]["content"] == FAILED.format(
        reason="tools/call: HTTP 429: rate limited")
    assert UNAVAILABLE in second[0]["content"] and a.llm.calls[1][1] == []  # no tools left to "try" instead
    assert s.down()


def test_a_bad_question_is_not_search_being_down(make):
    a, s = make()
    s.tools()
    FakeMCP.error = ToolError("objective is required")
    assert s._search("web_search", {}).startswith("SEARCH FAILED") and not s.down()


def test_search_that_works_is_unchanged(make):
    a, s = make(["Hawks won 27 to 9."])
    r = a.handle("Who won the Hawks game today?", a.conversation("chat"))
    tool = [m for m in a.llm.calls[0][0] if m["role"] == "tool"]
    assert r.tools == ["web_search"] and "Hawks 27, Eagles 9" in tool[0]["content"]
