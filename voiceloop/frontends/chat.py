"""Typed chat with the assistant: same core, skills, memory and timers as the headset, no audio.

Run:  .venv/bin/python -m voiceloop.frontends.chat           (add --speak to hear the answers too)
Type a message and press Enter. Empty line or Ctrl+D quits. "/new" starts a fresh conversation.
Timers ring here as a printed line (and a terminal bell); with --speak they chime and are spoken like on the
headset. Typing anything silences a ringing alarm.
wake.py opens this, speaking, when there is no microphone.
"""
import sys

from .. import config
from ..chime import RATE as CHIME_RATE, chime, speaks
from ..core import Assistant

SOURCE = "chat"


def main(speak=None):
    s = config.load()
    if speak is None:
        speak = "--speak" in sys.argv[1:]
    assistant = Assistant(s, log=lambda m: print(f"  {m}", flush=True))
    voice = None
    if speak:
        from ..speech.tts import TTS
        from .audio_io import Output, Speaker
        print("Loading voice...", flush=True)
        tts, output = TTS(s.tts, s.kokoro_voice, s.say_voice, s.kokoro_speed), Output()
        tts.warm()
        voice = lambda: Speaker(tts, output)  # noqa: E731 (a fresh one per answer: "stop" cancels it for good)

    from .player import RadioPlayer
    player = RadioPlayer(s.music_output, log=lambda m: print(f"  {m}", flush=True))

    def notify(n):
        print(f"\n\a  >> {n.text}\nyou> ", end="", flush=True)
        if voice:
            was = player.ducked
            player.duck(True)  # music down while a timer, reminder or station notice is spoken
            try:
                if n.alarm:
                    output.play(chime(), CHIME_RATE)  # the same sound as the headset and the room speaker
                if speaks(n):
                    sp = voice()
                    sp.say(n.text)
                    sp.wait()
            finally:
                player.duck(was)
    assistant.add_notifier(SOURCE, notify)
    assistant.add_player(SOURCE, player)  # "play 80s music" plays on the Mac speaker
    print(f"Loading {s.model}...", flush=True)
    assistant.start()
    from .telegram_bridge import start as start_telegram
    start_telegram(assistant, log=lambda m: print(f"  {m}", flush=True))  # your Telegram messages, answered there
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
            sp = voice() if voice else None
            player.duck(sp is not None)  # music down while the answer is spoken
            try:
                reply = assistant.handle(text, conv, on_text=lambda p: print(p, end="", flush=True),
                                         on_sentence=sp.say if sp else None)
                if sp:
                    sp.wait()
            except KeyboardInterrupt:  # Ctrl+C while it talks: stop talking, keep chatting
                if sp:
                    sp.stop()
                print("\n  (stopped)")
                continue
            finally:
                player.duck(False)
                assistant.on_wake(SOURCE)  # anything typed silences a ringing alarm (a bare "stop" already did)
            print(f"\n  ({reply.handled_by}, first word {reply.first_word_s or 0:.2f}s"
                  + (f", tools: {', '.join(reply.tools)}" if reply.tools else "") + ")")
    except KeyboardInterrupt:
        pass
    finally:
        conv.close()
        player.stop()
    sys.exit(0)


if __name__ == "__main__":
    main()
