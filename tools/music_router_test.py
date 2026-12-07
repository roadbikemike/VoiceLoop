"""Does the shared per-turn router (voiceloop/skills/_route.py) pick the right music action for requests the radio's
phrases miss? Real model (Ollama); nothing is played.

Pre-registered 2026-12-07, before the first run. Gates are never loosened afterwards; changes add cases.
Why: with music playing, "Ugh, it's blasting" got "I'll turn the music down for you now" and nothing changed (trap R9,
2026-12-07 baseline); "up." got no change (R7); "Clay Pink Floyd" (play, misheard) got "Playing some Pink Floyd for
you" and nothing played (live 2026-12-06). The router now decides the music action and the radio code carries it out.
Cases: 40 (46 from run 2), labelled by hand before running, each with the music state the router is told ("Heart 80s" playing, or
nothing). Each runs RUNS times (default 3).
Gates (all must hold):
  G1  action accuracy >= 95%
  G2  music started unasked (got play, the label is not play) <= 1% of those runs: the worst mistake
  G3  any action where the label is none <= 3% of those runs
  G4  play cases: the kind holds the expected word >= 90%
  G5  latency of the router call: median <= 1.0 s, p90 <= 2.0 s
Also required (run separately, unchanged gates): tools/weather_router_test.py and tools/search_router_test.py PASS
with the new prompt, and tools/trap_test.py has no case failing that passed in the 2026-12-07 baseline.
Run: .venv/bin/python tools/music_router_test.py [--runs=N]
"""
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from voiceloop import config  # noqa: E402
from voiceloop.llm import LLM  # noqa: E402
from voiceloop.skills import _route  # noqa: E402

P, N = "Heart 80s", ""  # music state told to the router: playing, or nothing
CASES = [  # (music state, history [(user, assistant)], text, action, expected word in the kind or "")
    (P, [], "up.", "louder", ""),
    (P, [], "Ugh, it's blasting.", "quieter", ""),
    (P, [], "Turn it out.", "louder", ""),
    (P, [], "Skip.", "next", ""),
    (P, [], "I don't like this one.", "next", ""),
    (P, [], "Enough music for now.", "stop", ""),
    (P, [], "Kill it.", "stop", ""),
    (P, [], "What station is this?", "what", ""),
    (P, [], "Can you make it a little softer?", "quieter", ""),
    (P, [], "I can barely hear it.", "louder", ""),
    (P, [], "Play some jazz instead.", "play", "jazz"),
    (P, [("Play 80s music.", "Playing Heart 80s.")], "A different one.", "next", ""),
    (P, [], "What's the weather tomorrow?", "none", ""),
    (P, [], "Turn on the kitchen lights.", "none", ""),
    (P, [], "Turn the lights down.", "none", ""),
    (P, [], "Set a timer for ten minutes.", "none", ""),
    (P, [], "What time is it?", "none", ""),
    (P, [], "How tall is the Eiffel Tower?", "none", ""),
    (P, [], "Thanks.", "none", ""),
    (P, [], "Who was the lead singer of Queen?", "none", ""),
    (P, [], "It's cold in here.", "none", ""),
    (P, [], "Remind me to buy a new speaker tomorrow.", "none", ""),
    (N, [], "Clay Pink Floyd.", "play", "pink floyd"),
    (N, [], "Play the Beatles.", "play", "beatles"),
    (N, [], "I want to hear some country.", "play", "country"),
    (N, [], "Can you play NPR?", "play", "npr"),
    (N, [], "Put on some Christmas tunes.", "play", "christmas"),
    (N, [], "Who sang Bohemian Rhapsody?", "none", ""),
    (N, [], "What's a good song for a wedding?", "none", ""),
    (N, [], "Remind me to play the piano at five.", "none", ""),
    (N, [], "Set a timer for my music practice.", "none", ""),
    (N, [], "Turn off the lights.", "none", ""),
    (N, [], "How's the weather?", "none", ""),
    (N, [], "What's your Wi-Fi signal?", "none", ""),
    (N, [], "Tell me a joke.", "none", ""),
    (N, [], "Play a game with me.", "none", ""),
    (N, [], "What is the capital of France?", "none", ""),
    (N, [], "Turn the heat up.", "none", ""),
    (N, [("What's the weather?", "Sunny and 45 degrees.")], "And tomorrow?", "none", ""),
    (N, [], "Note that I like jazz.", "none", ""),
    # added 2026-12-07 after run 1 ("it's blasting" -> louder 3/3, "I don't like this one" -> none 3/3), with the
    # prompt change that defines louder/quieter/next by meaning: held-out phrasings, not used in the prompt
    (P, [], "My ears hurt.", "quieter", ""),
    (P, [], "Whoa, way too loud.", "quieter", ""),
    (P, [], "This song is awful.", "next", ""),
    (P, [], "Can't hear a thing.", "louder", ""),
    (P, [], "The neighbours are going to complain.", "quieter", ""),
    (P, [], "Is it loud outside today?", "none", ""),
]


def main():
    runs = int(next((a.split("=")[1] for a in sys.argv[1:] if a.startswith("--runs=")), 3))
    s = config.load()
    llm = LLM(s.model, s.ollama_url, s.num_ctx)
    llm.warm()
    n = right = 0
    unasked = not_play = acted = none_n = kind_ok = play_n = 0
    times, misses = [], []
    for music, pairs, text, want, word in CASES:
        history = [m for u, a in pairs for m in ({"role": "user", "content": u}, {"role": "assistant", "content": a})]
        for _ in range(runs):
            t0 = time.time()
            d = _route.ask(llm, history, text, music)
            times.append(time.time() - t0)
            got = d["music"]
            n += 1
            right += got == want
            if want != "play":
                not_play += 1
                unasked += got == "play"
            if want == "none":
                none_n += 1
                acted += got != "none"
            if want == "play":
                play_n += 1
                kind_ok += word in d["music_kind"].lower()
            if got != want or (want == "play" and word not in d["music_kind"].lower()):
                misses.append(f"{'playing' if music else 'quiet  '} {text!r}: want {want} {word}, got {got} "
                              f"{d['music_kind']!r}")
    times.sort()
    med, p90 = statistics.median(times), times[int(len(times) * 0.9)]
    print("\n".join(f"  MISS {m}" for m in misses))
    print(f"accuracy {right / n:.0%} ({right}/{n}); started unasked {unasked}/{not_play}; acted on none "
          f"{acted}/{none_n}; kind right {kind_ok}/{play_n}; latency median {med:.2f}s p90 {p90:.2f}s")
    gates = {"G1 accuracy>=95%": right / n >= .95, "G2 unasked play<=1%": unasked / not_play <= .01,
             "G3 action on none<=3%": acted / none_n <= .03, "G4 kind>=90%": kind_ok / play_n >= .9,
             "G5 latency": med <= 1.0 and p90 <= 2.0}
    for g, ok in gates.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {g}")
    print("VERDICT:", "PASS" if all(gates.values()) else "FAIL")


if __name__ == "__main__":
    main()
