"""Headset front end: today's hands-free voice loop on the Mac's mic and speaker.

    "hey jarvis" -> record until you stop talking -> Whisper -> Assistant.handle() -> Kokoro, sentence by sentence.
    Follow-ups for a few seconds without the wake word. "stop" or "hey jarvis" while it talks cuts it off.

Run:  .venv/bin/python -m voiceloop.frontends.headset     (or .venv/bin/python wake.py)
Everything this file does is turn-taking and audio; the assistant itself is voiceloop.core.
"""
import os
import queue
import subprocess
import sys
import threading
import time

import numpy as np
import torch

from .. import HERE, config
from ..chime import RATE as CHIME_RATE, chime, speaks
from ..core import Assistant
from ..speech.stt import STT
from ..speech.tts import TTS
from . import audio_io
from .audio_io import BLOCK, RATE, MicError, Output, Speaker, drain, get_block
from .listening import END_RE, STOP_RE, THINK_RE, is_noise, not_for_me, repeats  # noqa: F401 (tests import them here)
from ..skills.radio import BARE_STOP
from .player import RadioPlayer

SOURCE = "headset"
VAD_N = 512
BLUETOOTH_LAG_S = 0.25  # how long after playback ends our own voice can still reach the mic
CHIME, END_CHIME = "/System/Library/Sounds/Tink.aiff", "/System/Library/Sounds/Bottle.aiff"

class Headset:
    def __init__(self, settings=None, assistant=None, stt=None, tts=None):
        """assistant/stt/tts: shared with another front end in the same process (device_ws --with-headset);
        whoever passes them has already started the assistant."""
        self.s = settings or config.load()
        self.shared = assistant is not None
        self.assistant = assistant or Assistant(self.s, log=lambda m: print(f"\n  {m}", flush=True))
        self.stt, self.tts = stt, tts
        self.output = Output()
        self.answering = threading.Event()  # set while an answer plays, so a timer waits its turn
        self.assistant.add_notifier(SOURCE, self.deliver)
        self.player = RadioPlayer(self.s.music_output, log=lambda m: print(f"\n  {m}", flush=True))
        self.assistant.add_player(SOURCE, self.player)

    # ----- notices (timers) -----
    def deliver(self, notice):
        for _ in range(120):  # wait up to a minute for an answer to finish
            if not self.answering.is_set():
                break
            time.sleep(0.5)
        print(f"\n  [{notice.text}]", flush=True)
        was = self.player.ducked
        self.player.duck(True)  # music down for a timer, reminder or station notice too
        try:
            if notice.alarm:  # the sound plays even with the voice off
                self.output.play(chime(), CHIME_RATE)
            if self.s.speak and speaks(notice):
                sp = Speaker(self.tts, self.output)
                sp.say(notice.text)
                sp.wait()
        finally:
            self.player.duck(was)  # back up, unless a conversation still has it down

    # ----- listening -----
    def record(self, q, wait_s, not_before=0.0):
        """Record until silence_ms of quiet after speech. Returns (audio, last_voice_time, voiced_s, level), or
        (None, None, 0, 0.0) if nobody starts speaking within wait_s. voiced_s = seconds the VAD heard speech;
        level = loudness (RMS) of that speech.
        Audio heard before `not_before` (the tail of our own voice) is skipped; everything after is kept."""
        audio, pending = [], np.zeros(0, np.float32)
        started, spoke, last_voice, voiced, energy = time.time(), False, None, 0, 0.0
        self.vad.reset_states()
        while True:
            block = get_block(q, not_before)
            audio.append(block)
            pending = np.concatenate([pending, block])
            while len(pending) >= VAD_N:
                chunk = pending[:VAD_N]
                p = float(self.vad(torch.from_numpy(chunk), RATE))
                pending = pending[VAD_N:]
                if p > 0.5:
                    spoke, last_voice = True, time.time()
                    voiced += 1
                    energy += float(np.mean(chunk ** 2))
            now = time.time()
            voiced_s = voiced * VAD_N / RATE
            level = (energy / voiced) ** 0.5 if voiced else 0.0
            if spoke and now - last_voice >= self.s.silence_ms / 1000:
                return np.concatenate(audio), last_voice, voiced_s, level
            if not spoke and now - started > wait_s:
                return None, None, 0, 0.0
            if now - started > self.s.max_s:
                return (np.concatenate(audio), last_voice, voiced_s, level) if spoke else (None, None, 0, 0.0)

    def watch_for_interrupt(self, q, active):
        """While `active()` (answer being made or spoken), listen for "hey jarvis" or a short "stop".
        Returns what interrupted it, or None if the answer finished."""
        drain(q)
        self.wake.reset()
        self.vad.reset_states()
        pending, seg, in_speech, last = np.zeros(0, np.float32), [], False, 0.0
        while active():
            try:
                _, block = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if self.wake.predict(block)["hey_jarvis"] >= self.s.wake_threshold:
                return '"hey jarvis"'
            pending = np.concatenate([pending, block])
            voiced = False
            while len(pending) >= VAD_N:
                voiced |= float(self.vad(torch.from_numpy(pending[:VAD_N]), RATE)) > 0.5
                pending = pending[VAD_N:]
            now = time.time()
            if voiced:
                in_speech, last = True, now
            if in_speech:
                seg.append(block)
                if now - last >= 0.35:  # a short phrase just ended: was it "stop"?
                    if 0.2 <= len(seg) * BLOCK / RATE <= 2.5:
                        heard = self.stt.transcribe(np.concatenate(seg))
                        if STOP_RE.search(heard):
                            return f'"{heard}"'
                    seg, in_speech = [], False
        return None

    # ----- start-up -----
    def load(self):
        from livekit.wakeword import WakeWordModel
        from silero_vad import load_silero_vad
        print(f"Mic: {audio_io.input_name()} | model: {self.s.model} | wake threshold {self.s.wake_threshold} | "
              f"end-of-question silence {self.s.silence_ms} ms")
        print("Loading (Whisper, wake word, speech detector, voice, LLM)...")
        if self.stt is None:
            self.stt = STT(self.s.whisper)
            self.stt.warm()
        self.wake = WakeWordModel(models=[os.path.join(HERE, "models/wakeword/hey_jarvis.onnx")])
        self.vad = load_silero_vad(onnx=True)
        if self.tts is None:
            self.tts = TTS(self.s.tts, self.s.kokoro_voice, self.s.say_voice, self.s.kokoro_speed)
            if self.s.speak:
                self.tts.warm()
        if not self.shared:
            self.assistant.start()
            from .telegram_bridge import start as start_telegram
            start_telegram(self.assistant, log=self.assistant.log)  # your Telegram messages, answered there

    def run(self):
        self.load()
        while True:  # if the mic stops (headset drops out), reopen it and carry on
            q = queue.Queue()
            stream = audio_io.open_mic(q)
            try:
                with stream:
                    if self.s.speak:  # open the speaker now, so a Bluetooth start-up hiccup happens here
                        try:
                            time.sleep(1.0)
                            self.output.ensure_open()
                        except RuntimeError as e:
                            print(f"  [speaker not ready yet: {e}; will retry when it speaks]", flush=True)
                    self.converse(q)
            except MicError as e:
                print(f"\n  [mic problem: {e}; reopening the mic]", flush=True)
                time.sleep(2)
                audio_io.reset_devices()

    # ----- the loop -----
    def converse(self, q):
        s = self.s
        while True:
            print('\nListening for "hey jarvis"...', flush=True)
            self.wake.reset()
            while True:
                score = self.wake.predict(get_block(q))["hey_jarvis"]
                if score >= s.wake_threshold:
                    break
            self.assistant.on_wake(SOURCE)
            self.player.duck(True)  # music down while we talk
            subprocess.Popen(["afplay", CHIME])
            print(f"  Woke (score {score:.2f}). Ask your question.", flush=True)
            conv = self.assistant.conversation(SOURCE)  # lasts until you go quiet or say goodbye
            try:
                self.conversation_loop(q, conv, score)
            finally:
                conv.close()
                self.player.duck(False)

    def conversation_loop(self, q, conv, score):
        s = self.s
        wait_s, strict, listen_from = s.no_speech_s, False, 0.0
        my_level = None  # loudness of the person who said "hey jarvis": follow-ups must come from them
        while True:
            clip, last_voice, voiced_s, level = self.record(q, wait_s, listen_from)
            if clip is None:
                print(f"  {'Conversation over.' if conv.history else 'Heard no question.'} Going back to listening.")
                if conv.history:
                    subprocess.Popen(["afplay", END_CHIME])
                else:
                    self.assistant.log_missed_wake(SOURCE, score)
                return
            speaker = None
            try:
                t_stt = time.time()
                text, conf = self.stt.transcribe_scored(clip)
                stt = time.time() - t_stt
                followup = my_level is not None
                why = not_for_me(text, voiced_s, level, conf, my_level if followup else None, s, strict)
                if why:
                    print(f"  (ignored: {text!r}; {why})")
                    wait_s = s.followup_s
                    continue
                my_level = level if my_level is None else max(my_level * 0.8, level)  # follows your voice
                print(f"  You said: {text}  ({voiced_s:.2f}s of speech, level {level:.3f}, confidence {conf:.2f})")
                if self.player.playing and BARE_STOP.fullmatch(text.lower().strip(" .!,")):
                    self.player.stop()  # "Jarvis... stop." while music plays: the music, not just the conversation
                    print("  Music off. Ending the conversation.")
                    subprocess.Popen(["afplay", END_CHIME])
                    return
                if END_RE.fullmatch(text.lower()):
                    print("  Ending the conversation.")
                    subprocess.Popen(["afplay", END_CHIME])
                    return
                print("  Answer: ", end="", flush=True)
                speaker = Speaker(self.tts, self.output) if s.speak else None
                think = bool(THINK_RE.search(text))
                if think:
                    print("(thinking mode) ", end="", flush=True)
                # Answer in the background while this thread listens for "stop" / "hey jarvis".
                result, cancel = {}, threading.Event()

                def work():
                    try:
                        result["r"] = self.assistant.handle(
                            text, conv, think=think, cancel=cancel,
                            on_sentence=speaker.say if speaker else None,
                            on_text=lambda p: print(p, end="", flush=True))
                    except Exception as e:
                        result["e"] = e

                worker = threading.Thread(target=work, daemon=True)
                self.answering.set()
                worker.start()
                by = self.watch_for_interrupt(q, lambda: worker.is_alive() or (speaker is not None and speaker.busy()))
                self.answering.clear()
                stopped = bool(by) and by != '"hey jarvis"'  # "stop" means be quiet, not "listen for more"
                if by:
                    cancel.set()
                    if speaker:
                        speaker.stop()
                    worker.join(timeout=10)
                    print(f"\n  [interrupted by {by}]", flush=True)
                print()
                if "e" in result:
                    raise result["e"]
                reply = result.get("r")
            except Exception as e:  # Ollama down, search failed, audio hiccup...: say so, keep running
                self.answering.clear()
                print(f"\n  [error: {type(e).__name__}: {e}]", flush=True)
                subprocess.run(["say", "Sorry, something went wrong."])  # works even if Kokoro is the problem
                drain(q)
                return
            if reply:
                total = (reply.first_word_at - last_voice) if reply.first_word_at else None
                to_audio = (speaker.first_audio - last_voice) if speaker and speaker.first_audio else None
                print(f"  [speech-to-text {stt:.2f}s | model first word {reply.first_word_s or 0:.2f}s | your last "
                      f"word -> first word {total or 0:.2f}s, -> voice starts {to_audio or 0:.2f}s "
                      f"(incl. {s.silence_ms} ms wait)]")
                self.assistant.record(reply, wake_score=score, stt_s=stt, to_audio_s=to_audio, interrupted_by=by)
                radio = reply.handled_by == "command:radio" or any(t.startswith("radio_") for t in reply.tools)
                if radio and self.player.playing:
                    # Music just started: end the conversation so it comes back up to full volume at once (it
                    # stayed ducked through the follow-up window), and Whisper stops hearing "Thank you." in it.
                    print("  Music on. Going back to listening.")
                    return
            # Skip only what the mic heard until our voice has finished: Bluetooth plays ~0.2 s behind. A blind
            # 0.6 s wait + drain used to cut the first word of quick follow-ups ("What's the weather" -> "the
            # weather"). After "stop", skip longer: the cut-off voice and your "stop" made phantom "Thank you"s.
            listen_from = time.time() + (1.5 if stopped else BLUETOOTH_LAG_S)
            strict = stopped  # next clip: a made-up-sounding phrase needs clearer speech to count
            print(f"  (Listening for a follow-up for {s.followup_s:.0f} s; no need to say hey jarvis.)", flush=True)
            wait_s = s.followup_s


def main():
    from . import stamp
    stamp.install()  # every console line starts with the time
    if not audio_io.has_input():
        print("No microphone found (connect the headset). Typed chat instead, answers spoken on the speaker; "
              "restart wake.py once the mic is connected.\n", flush=True)
        from . import chat
        chat.main(speak=config.load().speak)
        return
    try:
        Headset().run()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
