"""MCPClient: reconnects once when the session was dropped, never repeats a tool's own error or a timeout."""
import urllib.error

import pytest

from voiceloop import mcp_client
from voiceloop.mcp_client import MCPClient, MCPError, ToolError


def fake_sessions(monkeypatch, errors):
    made = []

    class Session:
        def __init__(self, url, timeout, token):
            made.append(self)

        def call(self, name, args):
            if errors:
                raise errors.pop(0)
            return "ok"
    monkeypatch.setattr(mcp_client, "MCPSession", Session)
    return made


def test_dropped_session_reconnects_once(monkeypatch):
    made = fake_sessions(monkeypatch, [MCPError("tools/call: HTTP 404", 404)])
    assert MCPClient("http://x").call("t", {}) == "ok" and len(made) == 2
    made = fake_sessions(monkeypatch, [urllib.error.URLError(ConnectionResetError()), MCPError("x", 404)])
    with pytest.raises(MCPError):
        MCPClient("http://x").call("t", {})
    assert len(made) == 2


@pytest.mark.parametrize("error", [ToolError("no such device"), urllib.error.URLError(TimeoutError()),
                                   urllib.error.URLError(ConnectionRefusedError()), MCPError("HTTP 401", 401)])
def test_other_errors_are_not_retried(monkeypatch, error):
    made = fake_sessions(monkeypatch, [error])
    client = MCPClient("http://x")
    with pytest.raises(type(error)):
        client.call("t", {})
    assert len(made) == 1
    assert client.call("t", {}) == "ok" and len(made) == (1 if isinstance(error, ToolError) else 2)
