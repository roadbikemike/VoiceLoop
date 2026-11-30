"""Shared test helpers. Offline by default; `pytest --live` also runs tests that need Ollama (and the internet).
Rule: new behaviour gets a new test; existing tests are never loosened to make a change pass."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voiceloop.base import Context  # noqa: E402
from voiceloop.config import Settings  # noqa: E402
from voiceloop.db import DB  # noqa: E402


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="run tests that need Ollama and the internet")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--live"):
        skip = pytest.mark.skip(reason="needs --live")
        for item in items:
            if "live" in item.keywords:
                item.add_marker(skip)


def pytest_configure(config):
    config.addinivalue_line("markers", "live: needs Ollama and the internet")


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeLLM:
    """Scripted model: `replies` is a list; each item is the text of one answer, or a list of tool calls
    [(name, args)] for a tool round. json() returns `json_reply` (a dict, or a function of the prompt)."""

    def __init__(self, replies=(), json_reply=None):
        self.replies, self.json_reply = list(replies), json_reply or {"facts": []}
        self.calls = []  # (messages, tool names, think)

    def stream(self, messages, tools=(), think=False):
        self.calls.append((messages, [t["function"]["name"] for t in tools], think))
        r = self.replies.pop(0) if self.replies else "Okay."
        if isinstance(r, tuple):  # (text, tool calls) in one answer: the model talks, then calls a tool
            for word in r[0].split(" "):
                yield "text", word + " "
            yield "tool_calls", [{"function": {"name": n, "arguments": a}} for n, a in r[1]]
            return
        if isinstance(r, list):
            yield "tool_calls", [{"function": {"name": n, "arguments": a}} for n, a in r]
            return
        for word in r.split(" "):
            yield "text", word + " "

    def json(self, prompt, schema, max_tokens=400, timeout=60):
        self.last_prompt = prompt
        return self.json_reply(prompt) if callable(self.json_reply) else self.json_reply

    def warm(self, system=None):
        pass


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "test.db"), mcp_url="")


@pytest.fixture
def ctx(settings):
    notices, logs = [], []
    c = Context(settings, DB(settings.db_path), FakeLLM(), Clock(), logs.append, notices.append)
    c.notices, c.logs = notices, logs
    return c


@pytest.fixture
def live_model():
    return os.environ.get("VOICE_MODEL", "qwen3.6:35b")


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False
