"""Telegram both ways: text the assistant from your phone and it answers there. Reminders, timers and watches set from
Telegram ring there too (their notices carry the source "telegram").

Runs inside the headset or chat process, so there is one assistant and one database (two processes would ring every
timer twice). Only messages from the owner's chat (TELEGRAM_HOME_CHANNEL) are handled; anything else is ignored and
logged without its text. Messages over an hour old (sent while the assistant was off) are skipped, with one note.
Message text goes through Telegram's servers.
"""
import threading
import time

from .. import telegram

SOURCE = "telegram"
MAX_AGE_S = 3600        # older messages were sent while it was off: skipped
IDLE_S = 30 * 60        # a new conversation after this long without a message
POLL_S = 50             # long poll: Telegram holds the request open until a message arrives
LIMIT = 4096            # Telegram's message length limit
HELLO = ("Hi! Ask me anything, or set reminders, timers and watches here; they'll ring in this chat. "
         "Send /new to start a fresh conversation.")


class TelegramBridge:
    def __init__(self, assistant, clock=time.time, log=print):
        self.assistant, self.settings, self.clock, self.log = assistant, assistant.settings, clock, log
        self.offset, self.conv, self.last = None, None, 0.0
        self.stopped = threading.Event()
        assistant.add_notifier(SOURCE, self.deliver)

    def send(self, text):
        if text:
            telegram.send(self.settings, text[:LIMIT], log=self.log)

    def deliver(self, notice):
        self.log("[telegram: delivering a notice]")
        self.send(notice.text)

    # ----- receiving -----
    def poll_once(self, timeout=0):
        """Fetch and handle new messages. False if Telegram couldn't be reached."""
        try:
            batch = telegram.updates(self.settings, self.offset, timeout)
        except Exception as e:
            self.log(f"[telegram receive failed: {telegram.hide(e)[:150]}]")
            return False
        skipped = 0
        for update in batch:
            self.offset = update["update_id"] + 1  # acknowledged on the next call, so each is handled once
            msg = update.get("message") or update.get("edited_message")
            if not msg:
                continue
            if str(msg.get("chat", {}).get("id")) != str(telegram.read(self.settings)[1]):
                self.log("[telegram: ignored a message from another chat]")
                continue
            if self.clock() - msg.get("date", self.clock()) > MAX_AGE_S:
                skipped += 1
                continue
            if skipped:
                self.log(f"[telegram: skipped {skipped} old message{'s' if skipped > 1 else ''}]")
                self._skipped(skipped)
                skipped = 0
            self.on_message(msg)
        if skipped:
            self.log(f"[telegram: skipped {skipped} old message{'s' if skipped > 1 else ''}]")
            self._skipped(skipped)
        return True

    def _skipped(self, n):
        self.send(f"I skipped {n} message{'s' if n > 1 else ''} sent while I was off (over an hour old). "
                  f"Send {'them' if n > 1 else 'it'} again if you still want {'them' if n > 1 else 'it'}.")

    def on_message(self, msg):
        text = (msg.get("text") or "").strip()
        self.log(f"[telegram received: {telegram.preview(text) if text else '(not text)'}]")
        if not text:
            return self.send("I can only read text messages for now.")
        if text.startswith("/start"):
            return self.send(HELLO)
        if text.startswith("/new"):
            self._new_conversation()
            return self.send("Okay, starting a new conversation.")
        if self.conv is None or self.clock() - self.last > IDLE_S:
            self._new_conversation()
        self.last = self.clock()
        started = time.time()
        try:
            reply = self.assistant.handle(text, self.conv)
        except Exception as e:
            self.log(f"[telegram: handling a message failed: {e}]")
            return self.send("Sorry, something went wrong with that one.")
        self.log(f"[telegram: answered by {reply.handled_by or 'the model'} in {time.time() - started:.1f}s]")
        self.send(reply.text.strip())

    def _new_conversation(self):
        if self.conv is not None:
            self.conv.close()
        self.conv = self.assistant.conversation(SOURCE)
        self.last = self.clock()

    # ----- life cycle -----
    def run(self):
        wait = 5
        while not self.stopped.is_set():
            if self.poll_once(POLL_S):
                wait = 5
            else:
                self.stopped.wait(wait)
                wait = min(wait * 2, 300)

    def stop(self):
        self.stopped.set()


def start(assistant, log=print):
    """Start the bridge in the background if Telegram is set up and turned on. Returns it, or None."""
    if not getattr(assistant.settings, "telegram_inbound", True):
        return None
    if not telegram.configured(assistant.settings):
        log("[telegram: not set up; messages from Telegram are off]")
        return None
    bridge = TelegramBridge(assistant, log=log)
    threading.Thread(target=bridge.run, daemon=True).start()
    log("[telegram: listening for your messages]")
    return bridge
