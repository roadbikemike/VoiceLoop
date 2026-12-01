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
    if not ok:
        log("[telegram: message refused]")
    return ok
