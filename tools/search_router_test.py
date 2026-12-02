"""Does the model decide better than the word list when a message needs a web search first?

Pre-registered 2026-12-02, before the first run. Gates are never loosened afterwards; changes add cases or arms.

Why: the model rarely searches by itself, so web_search.before_llm runs a search first when CURRENT_RE ("latest",
"today", "price", "score"...) matches the message, except small talk (SMALL_TALK) and watch messages (ABOUT_WATCH).
2026-12-02: "how are you today" went to the web because of the word "today"; SMALL_TALK was added to stop that, which is
one more word list. Arm R replaces all three with one small model call that reads the last messages and says whether
the latest one needs facts from the internet. Arm W is the word-list logic as it is in the code today.

55 messages (45 + 10 added before run 3), labelled by hand before running (below), each run RUNS times (default 3) per arm.
needs_web = true only for things that change or the model cannot know: news, scores, prices, store hours, recent
releases, who currently holds a job. False for: small talk, maths, how-to and general knowledge, timers/music/reminders,
weather (its own tool), the home's sensors, watches (their own tools), personal notes, and follow-ups to those.

Gates for R (all must hold, or the word list stays):
  G1  accuracy >= 95%
  G2  false alarms (a search on a message that needs none) <= 5%
  G3  misses (no search when one is needed) <= 5%
  G4  accuracy >= the word list's (arm W)
  G5  latency of the router call: median <= 1.0 s, p90 <= 2.0 s
Run: .venv/bin/python tools/search_router_test.py [--runs=N]
"""
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from voiceloop import config  # noqa: E402
from voiceloop.llm import LLM  # noqa: E402
from voiceloop.skills import _route  # noqa: E402
import re  # noqa: E402

# Frozen copies of the word lists removed from the web-search skill on 2026-12-02 (arm W).
CURRENT_RE = re.compile(r"\b(latest|newest|recent(ly)?|current(ly)?|today|tonight|yesterday|this (week|weekend|"
                        r"month|year|season)|last (night|game|match|race|week)|news|headlines?|score|scores|won|win|"
                        r"winner|beat|beats|lose|lost|result|results|standings|price|prices|stock|open now|open today|"
                        r"release(d)?|election|who is the|right now|tomorrow|upcoming|next (game|match|race))\b", re.I)
SMALL_TALK = re.compile(r"\bhow (are|r) (you|u)\b|\bhow'?s (it going|your day)\b|\bhow do you (feel|do)\b", re.I)
ABOUT_WATCH = re.compile(r"\bwatch(es|ing)?\b|keep an eye|let me know (if|when)|(notify|alert|tell) me (if|when)", re.I)

NEWS = [("who won the game last night", "The Bengals won twenty-four to twenty-one.")]
WX = [("what's the weather", "Cloudy and 47 degrees, wind six miles per hour from the south.")]

# (conversation before, message, needs a web search)
CASES = [
    # --- needs the web
    ([], "who won the Bengals game last night", True),
    ([], "what's the latest news on the election", True),
    ([], "what's the price of Bitcoin right now", True),
    ([], "is the bike shop on Main Street open today", True),
    ([], "when does the new iPhone come out", True),
    ([], "who is the prime minister of the UK", True),
    ([], "what are the top headlines", True),
    ([], "did the Reds trade anyone this week", True),
    ([], "what movies are in theaters", True),
    ([], "how much does a Tesla Model 3 cost", True),
    ([], "what's the score of the game", True),
    ([], "has the road closure on Route 4 been lifted", True),
    ([], "when is the next Tour de France stage", True),
    ([], "what's the exchange rate from dollars to euros", True),
    (NEWS, "and who scored", True),
    (NEWS, "what about the Browns", True),
    # added 2026-12-02 after run 2 (before run 3), so the revised prompt is also tested on messages it was not tuned on
    ([], "who won the Super Bowl this year", True),
    ([], "is Starbucks open right now", True),
    ([], "what's the stock price of Apple", True),
    ([], "what's the latest cycling news", True),
    ([], "how much is a gallon of milk these days", True),
    ([], "how do I replace a bike tire", False),
    ([], "stop watching the Elm Road house", False),
    ([], "track the price of my Pine Lane house every day", False),
    ([], "how do I make pancakes", False),
    ([], "what's today's date", False),
    # --- small talk, even with a time word in it
    ([], "how are you today", False),
    ([], "how's your day going", False),
    ([], "good morning", False),
    ([], "thanks", False),
    ([], "what a long day today", False),
    ([], "tell me a joke", False),
    # --- knowledge and maths the model has
    ([], "what's two hundred times fifteen", False),
    ([], "who wrote Pride and Prejudice", False),
    ([], "how do I boil an egg", False),
    ([], "how do I fix a bike chain", False),
    ([], "what's the capital of France", False),
    ([], "explain how a refrigerator works", False),
    ([], "how many days until Christmas", False),
    # --- handled by something else
    ([], "what's the weather today", False),
    ([], "will it rain tomorrow", False),
    ([], "is the garage door open", False),
    ([], "what's the temperature in the house", False),
    ([], "watch the price of 12 Oak Street", False),
    ([], "set a timer for ten minutes", False),
    ([], "play some jazz", False),
    ([], "remind me to buy milk today", False),
    ([], "what do you know about me", False),
    # --- follow-ups after something else
    (WX, "what about tomorrow", False),
    (WX, "which direction is the wind", False),
    (WX, "thanks", False),
    ([("what's the capital of France", "Paris.")], "what about Germany", False),
    ([("how do I boil an egg", "Cover it with cold water and boil for nine minutes.")], "and for a soft one", False),
    ([("who won the game last night", "The Bengals won.")], "thanks, how are you", False),
    ([("tell me a joke", "Why did the chicken cross the road?")], "I don't know, why", False),
]

SCHEMA = {"type": "object", "properties": {"needs_web": {"type": "boolean"}}, "required": ["needs_web"]}
PROMPT = ("A voice assistant can search the internet. Decide whether the user's LAST message needs a web search to be "
          "answered correctly: things that change or that the assistant cannot know (news, sports results, prices, "
          "opening hours, recent releases, who currently holds a job, anything happening now). It does NOT need one for "
          "small talk (even if it mentions today), maths, how-to and general knowledge, timers, music, reminders, "
          "the weather (a separate tool), the home's sensors, price watches, or what it knows about the user. Use the "
          "earlier messages: a follow-up to a news or sports answer needs a search; a follow-up to anything else does "
          "not.\n\nConversation so far:\n{context}\n\nLast message from the user: {text}")


def context(pairs):
    return "\n".join(f"user: {u}\nassistant: {a}" for u, a in pairs) or "(none)"


def route_w(pairs, text):
    return bool(CURRENT_RE.search(text)) and not SMALL_TALK.search(text) and not ABOUT_WATCH.search(text)


def make_router(llm):
    def route_r(pairs, text):
        t0 = time.time()
        history = [m for u, a in pairs for m in ({"role": "user", "content": u}, {"role": "assistant", "content": a})]
        r = _route.ask(llm, history, text)  # arm R is the shared prompt the assistant uses
        route_r.times.append(time.time() - t0)
        return r["needs_web"]
    route_r.times = []
    return route_r


def score(route, runs):
    n = right = fp = neg = miss = pos = 0
    misses = []
    for pairs, text, want in CASES:
        for _ in range(runs):
            got = route(pairs, text)
            n += 1
            right += got == want
            neg += not want
            pos += want
            fp += got and not want
            miss += want and not got
            if got != want:
                misses.append(f"{'MISSED' if want else 'FALSE ALARM'}: {text!r}")
    return {"acc": right / n, "fp": fp / max(neg, 1), "miss": miss / max(pos, 1), "n": n, "misses": sorted(set(misses))}


def main():
    runs = int(next((a.split("=")[1] for a in sys.argv[1:] if a.startswith("--runs=")), 3))
    s = config.load()
    llm = LLM(s.model, s.ollama_url, s.num_ctx)
    llm.warm()
    router = make_router(llm)
    w, r = score(route_w, 1), score(router, runs)
    for name, x in (("W (word list)", w), ("R (model)", r)):
        print(f"{name:14s} accuracy {x['acc']:.0%}  false alarms {x['fp']:.0%}  misses {x['miss']:.0%}  ({x['n']} calls)")
        for m in x["misses"]:
            print("   ", m)
    t = router.times
    med, p90 = statistics.median(t), sorted(t)[int(len(t) * 0.9)]
    print(f"R latency: median {med:.2f}s, p90 {p90:.2f}s over {len(t)} calls")
    gates = {"G1 accuracy>=95%": r["acc"] >= .95, "G2 false alarms<=5%": r["fp"] <= .05, "G3 misses<=5%": r["miss"] <= .05,
             "G4 >= word list": r["acc"] >= w["acc"], "G5 latency": med <= 1.0 and p90 <= 2.0}
    for g, ok in gates.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {g}")
    print("VERDICT:", "PASS" if all(gates.values()) else "FAIL (the word list stays)")


if __name__ == "__main__":
    main()
