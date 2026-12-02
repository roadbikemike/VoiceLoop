"""Telegram both ways: messages from the owner's chat are answered there; reminders and timers set from Telegram ring
there. Written 2026-11-30 before the code. Fake Telegram (no network), fake model, fake clock."""
import io
import json

import pytest

from conftest import Clock, FakeLLM
from voiceloop import telegram
from voiceloop.base import Notice
from voiceloop.core import Assistant
from voiceloop.db import DB
from voiceloop.frontends import telegram_bridge
from voiceloop.frontends.telegram_bridge import TelegramBridge

OWNER, STRANGER = 555, 777
T0 = 1_800_000_000.0


class FakeTelegram:
    def __init__(self):
        self.queue, self.sent, self.fail = [], [], None
        self.next_id = 100

    def message(self, text=None, chat=OWNER, age=0, **extra):
        self.next_id += 1
        msg = {"message_id": self.next_id, "chat": {"id": chat}, "date": int(T0 - age), **extra}
        if text is not None:
            msg["text"] = text
        self.queue.append({"update_id": self.next_id, "message": msg})

    def updates(self, settings, offset=None, timeout=50):
        if self.fail:
            raise self.fail
        return [u for u in self.queue if offset is None or u["update_id"] >= offset]

    def send(self, settings, text, log=lambda m: None):
        self.sent.append(text)
        return True


@pytest.fixture
def tg(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(telegram, "updates", fake.updates)
    monkeypatch.setattr(telegram, "send", fake.send)
    monkeypatch.setattr(telegram, "read", lambda settings: ("123456:secret", str(OWNER)))
    return fake


@pytest.fixture
def bridge(settings, tg):
    clock, logs = Clock(T0), []
    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), clock=clock, log=logs.append)
    b = TelegramBridge(a, clock=clock, log=logs.append)
    b.logs, b.clock_obj = logs, clock
    return b


def test_owner_message_is_answered_in_telegram(bridge, tg):
    tg.message("set a timer for 5 minutes")
    assert bridge.poll_once() is True
    assert tg.sent == ["Okay, 5 minute timer, starting now."]


def test_model_answers_too(bridge, tg):
    bridge.assistant.llm.replies = ["Hello there."]
    tg.message("hi")
    bridge.poll_once()
    assert tg.sent == ["Hello there."]


def test_stranger_is_ignored_and_not_logged(bridge, tg):
    tg.message("set a timer for 5 minutes", chat=STRANGER)
    bridge.poll_once()
    assert tg.sent == [] and any("another chat" in m for m in bridge.logs)
    assert not any("timer" in m for m in bridge.logs)


def test_non_text(bridge, tg):
    tg.message(voice={"duration": 3})
    bridge.poll_once()
    assert tg.sent == ["I can only read text messages for now."]


def test_old_messages_are_skipped_and_summed_up(bridge, tg):
    tg.message("set a timer for 5 minutes", age=2 * 3600)
    tg.message("set a timer for 9 minutes", age=3 * 3600)
    tg.message("hi", age=60)
    bridge.assistant.llm.replies = ["Hi."]
    bridge.poll_once()
    assert tg.sent == ["I skipped 2 messages sent while I was off (over an hour old). Send them again if you still "
                       "want them.", "Hi."]
    assert bridge.assistant.ctx.skills["timers"].active() == []


def test_each_message_is_handled_once(bridge, tg):
    bridge.assistant.llm.replies = ["One.", "Two."]
    tg.message("first")
    bridge.poll_once()
    bridge.poll_once()
    assert tg.sent == ["One."]


def test_reminder_set_in_telegram_rings_in_telegram(bridge, tg):
    tg.message("remind me in 10 minutes to stretch")
    bridge.poll_once()
    assert tg.sent[0].startswith("Okay, I'll remind you to stretch")
    bridge.clock_obj.t += 601
    bridge.assistant.ctx.skills["reminders"].tick()
    assert tg.sent[1] == "Reminder: stretch."


def test_headset_reminder_stays_on_the_headset(bridge, tg):
    heard = []
    bridge.assistant.add_notifier("headset", heard.append)
    bridge.assistant.notify(Notice("Reminder: stretch.", source="headset"))
    assert tg.sent == [] and [n.text for n in heard] == ["Reminder: stretch."]


def test_conversation_resets_after_idle_and_on_new(bridge, tg):
    bridge.assistant.llm.replies = ["A.", "B.", "C.", "D."]
    tg.message("one")
    bridge.poll_once()
    first = bridge.conv.id
    tg.message("two")
    bridge.poll_once()
    assert bridge.conv.id == first
    bridge.clock_obj.t += 31 * 60
    tg.message("three")
    bridge.poll_once()
    assert bridge.conv.id != first
    third = bridge.conv.id
    tg.message("/new")
    bridge.poll_once()
    assert bridge.conv.id != third and tg.sent[-1] == "Okay, starting a new conversation."


def test_start_command_greets(bridge, tg):
    tg.message("/start")
    bridge.poll_once()
    assert tg.sent[0].startswith("Hi! Ask me anything")


def test_receive_error_is_survived_and_token_hidden(bridge, tg):
    tg.fail = OSError("boom https://api.telegram.org/bot123456:secretsecretsecret/getUpdates")
    assert bridge.poll_once() is False
    assert any("telegram receive failed" in m for m in bridge.logs)
    assert not any("secret" in m for m in bridge.logs)


def test_long_reply_is_cut_to_telegram_limit(bridge, tg):
    bridge.assistant.llm.replies = ["word " * 2000]
    tg.message("tell me a story")
    bridge.poll_once()
    assert len(tg.sent[0]) <= 4096


def test_a_failing_message_does_not_stop_the_bridge(bridge, tg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(bridge.assistant, "handle", boom)
    tg.message("hi")
    assert bridge.poll_once() is True
    assert tg.sent == ["Sorry, something went wrong with that one."]


def test_not_started_without_telegram(settings, monkeypatch):
    monkeypatch.setattr(telegram, "read", lambda settings: (None, None))
    logs = []
    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=logs.append)
    assert telegram_bridge.start(a, log=logs.append) is None
    assert any("not set up" in m for m in logs)


def test_not_started_when_turned_off(settings, tg):
    settings.telegram_inbound = False
    a = Assistant(settings, db=DB(settings.db_path), llm=FakeLLM(), log=lambda m: None)
    assert telegram_bridge.start(a, log=lambda m: None) is None


# ----- the HTTP call itself -----
def test_updates_request(monkeypatch, settings):
    monkeypatch.setattr(telegram, "read", lambda s: ("123456:abc", "555"))
    seen = {}

    def urlopen(url, timeout=None):
        seen["url"], seen["timeout"] = url, timeout
        return io.BytesIO(json.dumps({"ok": True, "result": [{"update_id": 7}]}).encode())
    monkeypatch.setattr(telegram.urllib.request, "urlopen", urlopen)
    assert telegram.updates(settings, offset=7, timeout=50) == [{"update_id": 7}]
    assert "/getUpdates?" in seen["url"] and "offset=7" in seen["url"] and "timeout=50" in seen["url"]
    assert seen["timeout"] > 50


def test_updates_refused_raises_without_token(monkeypatch, settings):
    monkeypatch.setattr(telegram, "read", lambda s: ("123456:abcdefghijk", "555"))
    monkeypatch.setattr(telegram.urllib.request, "urlopen",
                        lambda url, timeout=None: io.BytesIO(b'{"ok": false, "description": "Conflict"}'))
    with pytest.raises(RuntimeError) as e:
        telegram.updates(settings)
    assert "Conflict" in str(e.value) and "abcdefghijk" not in str(e.value)
