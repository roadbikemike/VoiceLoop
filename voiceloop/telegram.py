"""Send a message to the owner's Telegram chat. The bot token and chat id are read from a private settings file
(settings.telegram_env, variables TELEGRAM_BOT_TOKEN and TELEGRAM_HOME_CHANNEL) at send time; they are never stored,
logged or printed here. The message text goes to Telegram's servers."""
import json
import os
import re
import urllib.parse
import urllib.request

TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{3,}")


def read(settings):
    """(token, chat id), or (None, None) if the file or either value is missing."""
    found = {}
    try:
        with open(os.path.expanduser(settings.telegram_env)) as f:
            for line in f:
                m = re.match(r"\s*(?:export\s+)?(TELEGRAM_BOT_TOKEN|TELEGRAM_HOME_CHANNEL)=(.*)", line)
                if m and m.group(1) not in found:
                    found[m.group(1)] = m.group(2).strip().strip("'\"")
    except OSError:
        pass
    token, chat = found.get("TELEGRAM_BOT_TOKEN"), found.get("TELEGRAM_HOME_CHANNEL")
    return (token, chat) if token and chat else (None, None)


def configured(settings):
    return read(settings)[0] is not None


def hide(text):
    return TOKEN_RE.sub("<hidden>", str(text))


def updates(settings, offset=None, timeout=50):
    """New messages for the bot (long poll: waits up to `timeout` s). Raises on failure, with the token hidden."""
    token, _ = read(settings)
    if not token:
        raise RuntimeError("telegram is not set up")
    query = {"timeout": timeout, "allowed_updates": json.dumps(["message", "edited_message"])}
    if offset is not None:
        query["offset"] = offset
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates?"
                                    + urllib.parse.urlencode(query), timeout=timeout + 15) as r:
            data = json.load(r)
    except Exception as e:
        raise RuntimeError(hide(e)) from None
    if not data.get("ok"):
        raise RuntimeError(f"telegram refused: {hide(data.get('description', ''))[:100]}")
    return data.get("result", [])


def preview(text, n=80):
    """One line, cut to n characters, for the console log."""
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def send(settings, text, log=lambda m: None):
    """True if Telegram accepted the message. Errors are logged with the token hidden."""
    token, chat = read(settings)
    if not token:
        log("[telegram: not set up]")
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
            ok = json.load(r).get("ok") is True
    except Exception as e:
        log(f"[telegram failed: {hide(e)[:150]}]")
        return False
    log(f"[telegram sent: {preview(text)}]" if ok else "[telegram: message refused]")
    return ok
