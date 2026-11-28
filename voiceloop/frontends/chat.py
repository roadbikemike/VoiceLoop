"""Typed chat with the assistant: same core, skills, memory and timers as the headset, no audio.

Run:  .venv/bin/python -m voiceloop.frontends.chat
Type a message and press Enter. Empty line or Ctrl+D quits. "/new" starts a fresh conversation.
Timers ring here as a printed line (and a terminal bell).
"""
import sys

from .. import config
from ..core import Assistant

SOURCE = "chat"


def main():
    s = config.load()
    assistant = Assistant(s, log=lambda m: print(f"  {m}", flush=True))
    assistant.add_notifier(SOURCE, lambda n: print(f"\n\a  >> {n.text}\nyou> ", end="", flush=True))
    print(f"Loading {s.model}...", flush=True)
    assistant.start()
    conv = assistant.conversation(SOURCE)
    print("Ready. Type a message (empty line to quit, /new for a fresh conversation).")
    try:
        while True:
            try:
                text = input("you> ").strip()
            except EOFError:
                break
            if not text:
                break
            if text == "/new":
                conv.close()
                conv = assistant.conversation(SOURCE)
                print("  (new conversation)")
                continue
            print("jarvis> ", end="", flush=True)
            reply = assistant.handle(text, conv, on_text=lambda p: print(p, end="", flush=True))
            print(f"\n  ({reply.handled_by}, first word {reply.first_word_s or 0:.2f}s"
                  + (f", tools: {', '.join(reply.tools)}" if reply.tools else "") + ")")
    except KeyboardInterrupt:
        pass
    finally:
        conv.close()
    sys.exit(0)


if __name__ == "__main__":
    main()
