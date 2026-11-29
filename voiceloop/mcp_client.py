"""Minimal MCP client over streamable HTTP (JSON-RPC over POST), standard library only.

Used for Parallel's free, keyless web search MCP (https://search.parallel.ai/mcp) and Home Assistant's MCP server
(token in an Authorization header). Web results are untrusted text: the model reads them as data, never as instructions.
"""
import json
import threading
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-06-18"


class MCPError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code  # HTTP status, when the server refused the request


class ToolError(MCPError):
    """The tool ran and reported an error: retrying on a new session would only repeat it."""


class MCPSession:
    def __init__(self, url, timeout=20, token=None):
        self.url, self.timeout, self.sid, self._id = url, timeout, None, 0
        self.auth = {"Authorization": f"Bearer {token}"} if token else {}
        self._post("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                  "clientInfo": {"name": "voiceloop", "version": "0.1"}})
        self._post("notifications/initialized", notify=True)

    def _post(self, method, params=None, notify=False):
        body = {"jsonrpc": "2.0", "method": method}
        if not notify:
            self._id += 1
            body["id"] = self._id
        if params is not None:
            body["params"] = params
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.auth}
        if self.sid:
            headers.update({"Mcp-Session-Id": self.sid, "MCP-Protocol-Version": PROTOCOL_VERSION})
        req = urllib.request.Request(self.url, json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                if method == "initialize":
                    self.sid = r.headers.get("mcp-session-id")
                ctype = (r.headers.get("content-type") or "").lower()
                text = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise MCPError(f"{method}: HTTP {e.code}: {e.read()[:200]!r}", e.code) from e
        if notify or not text.strip():
            return None
        if "text/event-stream" in ctype:
            frames = [json.loads(l[5:].strip()) for l in text.splitlines()
                      if l.startswith("data:") and l[5:].strip() not in ("", "[DONE]")]
            msg = next((f for f in frames if f.get("id") == body.get("id")), frames[-1] if frames else {})
        else:
            msg = json.loads(text)
        if msg.get("error"):
            raise MCPError(f"{method}: {msg['error']}")
        return msg.get("result")

    def list_tools(self):
        return self._post("tools/list", {})["tools"]

    def call(self, name, arguments):
        res = self._post("tools/call", {"name": name, "arguments": arguments}) or {}
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise ToolError(text[:300] or "tool error")
        return text


def session_dropped(e):
    """True when the server forgot our session or dropped the connection: worth one reconnect. Timeouts, refused
    connections and tool errors are not (a retry would just wait or fail again)."""
    if isinstance(e, ToolError):
        return False
    if isinstance(e, MCPError):
        return e.code in (400, 404)  # MCP servers answer an unknown session id with 404 (some with 400)
    reason = getattr(e, "reason", e)  # urllib wraps socket errors in URLError
    return isinstance(reason, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))


class MCPClient:
    """One MCP connection that several threads can share: connects on first use, calls one at a time, and
    reconnects once if the session was dropped."""

    def __init__(self, url, timeout=20, token=None):
        self.url, self.timeout, self.token = url, timeout, token
        self.session, self.lock = None, threading.Lock()

    def _run(self, fn):
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.session is None:
                        self.session = MCPSession(self.url, self.timeout, self.token)
                    return fn(self.session)
                except Exception as e:
                    if not isinstance(e, ToolError):
                        self.session = None
                    if attempt == 2 or not session_dropped(e):
                        raise

    def call(self, name, arguments):
        return self._run(lambda s: s.call(name, arguments))

    def list_tools(self):
        return self._run(lambda s: s.list_tools())
