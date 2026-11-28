"""Time from the question to the first speech audio being ready, sentence mode vs first-clause mode.
first audio ready = time the first speakable piece arrives + Kokoro time for that piece (what Speaker does)."""
import statistics
import sys
import time

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__))))
from voiceloop import config  # noqa: E402
from voiceloop.core import Assistant  # noqa: E402
from voiceloop.db import DB  # noqa: E402
from voiceloop.speech.tts import TTS  # noqa: E402

QUESTIONS = ["Why is the sky blue?", "How do I make a good cup of coffee?", "What is the capital of Australia?",
             "Tell me something interesting about octopuses.", "How far away is the moon?",
             "What should I pack for a weekend camping trip?", "How do vaccines work?",
             "What's the difference between a crocodile and an alligator?", "Explain how a bicycle stays upright.",
             "What is a good stretch for a sore lower back?"]

s = config.load()
s.mcp_url = ""          # no web search, so timings compare the speaking path only
tts = TTS(s.tts, s.kokoro_voice)
tts.warm()
a = Assistant(s, db=DB(":memory:"), log=lambda m: None)
a.start()
rows = {0: [], 4: []}
for i, q in enumerate(QUESTIONS):
    for mode in ((0, 4) if i % 2 == 0 else (4, 0)):
        s.first_clause_words = mode
        first = {}

        def on_sentence(text, t0=time.time()):
            if "t" not in first:
                first.update(t=time.time(), text=text)

        t0 = time.time()
        a.handle(q, a.conversation("measure"), on_sentence=on_sentence)
        t_tts = time.time()
        tts.synthesize(first["text"])
        tts_s = time.time() - t_tts
        rows[mode].append((first["t"] - t0, tts_s, first["t"] - t0 + tts_s, first["text"]))
for mode, label in ((0, "whole first sentence"), (4, "first clause (>=4 words)")):
    r = rows[mode]
    print(f"{label:<26} text ready median {statistics.median(x[0] for x in r):.2f}s | kokoro median "
          f"{statistics.median(x[1] for x in r):.2f}s | FIRST AUDIO median {statistics.median(x[2] for x in r):.2f}s "
          f"(min {min(x[2] for x in r):.2f}, max {max(x[2] for x in r):.2f})")
for x0, x4 in zip(rows[0], rows[4]):
    print(f"  {x0[2]:.2f}s -> {x4[2]:.2f}s   {x4[3][:70]!r}")
