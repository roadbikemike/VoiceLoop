"""Ollama client. Every request sends the same num_ctx and keep_alive=-1, so the model stays loaded
(changing num_ctx forces an 11-14 s reload)."""
import json
import urllib.request


class LLM:
    def __init__(self, model, url="http://localhost:11434", num_ctx=8192):
        self.model, self.url, self.num_ctx = model, url.rstrip("/"), num_ctx

    def _request(self, body, timeout, path="/api/chat"):
        body = {"model": self.model, "keep_alive": -1, **body,
                "options": {"num_ctx": self.num_ctx, **body.get("options", {})}}
        req = urllib.request.Request(self.url + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout)

    def stream(self, messages, tools=(), think=False):
        """Yields ("thinking", text), ("text", piece) and ("tool_calls", [calls]) as the answer streams."""
        with self._request({"stream": True, "think": think, "messages": messages, "tools": list(tools)}, 300) as r:
            for line in r:
                msg = json.loads(line).get("message", {})
                if msg.get("thinking"):
                    yield "thinking", msg["thinking"]
                if msg.get("tool_calls"):
                    yield "tool_calls", msg["tool_calls"]
                if msg.get("content"):
                    yield "text", msg["content"]

    def json(self, prompt, schema, max_tokens=400, timeout=60):
        """One structured answer (temperature 0) matching a JSON schema."""
        with self._request({"stream": False, "think": False, "format": schema,
                            "options": {"temperature": 0, "num_predict": max_tokens},
                            "messages": [{"role": "user", "content": prompt}]}, timeout) as r:
            return json.loads(json.loads(r.read())["message"]["content"])

    def warm_prefix(self, text):
        """Process a user message that will start with `text` (the fixed part of a prompt), so later prompts starting
        the same way resume right after it. This model (hybrid, llama.cpp) resumes only from saved points ~4 and
        ~516 tokens before the end of an earlier prompt; a prompt that differs in its last few dozen tokens re-read
        ~516 of them each time (0.48 s for the router), 0.15 s once this point exists (measured 2026-12-07). Sent raw
        in Qwen's chat format: if the format ever differs, nothing breaks, the gain is just lost."""
        with self._request({"stream": False, "raw": True, "prompt": "<|im_start|>user\n" + text,
                            "options": {"num_predict": 1}}, 300, path="/api/generate") as r:
            r.read()

    def warm(self, system=None, tools=()):
        """Load the model now, with the same settings real requests use. Given the system prompt and the tools a
        real request sends, Ollama also keeps that prompt start processed, so the next question doesn't wait for
        it (it reuses a matching prompt start; the tools are part of it)."""
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": "Say ready."}]
        with self._request({"stream": False, "think": False, "options": {"num_predict": 1},
                            "messages": msgs, "tools": list(tools)}, 300) as r:
            r.read()
