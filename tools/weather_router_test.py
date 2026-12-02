"""Does the model decide on its own when a message needs the weather, better than the word list?

Pre-registered 2026-12-02, before the first run. Gates are never loosened afterwards; changes add cases or arms.

Why: the model never calls get_weather by itself (0 of 24 turns, measured 2026-12-02), so the assistant fetches the
forecast first when a word list says "weather question" (weather.weather_request). The founder does not want word
lists. Arm R replaces the list with one small model call: it reads the last messages and says whether the last one
needs the weather, for which day, and for which place. Arm W is the word list as it is in the code today.

Cases: 44 messages, each with the conversation before it, labelled by hand before running (below). Each case runs
RUNS times (default 3) per arm.

Gates for R (all must hold, or the word list stays):
  G1  needs-weather accuracy >= 95%
  G2  false alarms on the non-weather cases <= 5%
  G3  accuracy >= the word list's (arm W)
  G4  day correct >= 90% where a day is labelled; place correct on every case where one is labelled
  G5  latency of the router call: median <= 1.0 s, p90 <= 2.0 s
Run: .venv/bin/python tools/weather_router_test.py [--runs=N]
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

# Frozen copy of the weather word list removed from voiceloop/skills/weather.py on 2026-12-02 (arm W).
WEATHER_RE = re.compile(r"\b(weather|forecast|temperature|temp|temps|rain(ing|y)?|snow(ing)?|wind(y)?|sunny|cold|hot|"
                        r"umbrella|jacket|ride|biking|bike|cycling|outdoors|gloves|layers|good (day|time) to go out)\b", re.I)
PLACE_RE = re.compile(r"\b(?:in|for|at|near)\s+([A-Z][\w.'-]*(?:[ ,]+[A-Z][\w.'-]*)*)")
DAYS_RE = [(re.compile(r"\b(this week|next week|week|weekend|next few days|coming days)\b", re.I), 7),
           (re.compile(r"\b(tomorrow|tonight)\b", re.I), 2)]
FOLLOWUP_RE = re.compile(r"^\W*(and|so|ok(ay)?|what|how)?\W*(about|for|is it|will it be|'s it)?\W*(like\W*)?"
                         r"(tomorrow( (morning|afternoon|evening|night))?|tonight|today|this (morning|afternoon|evening|weekend|week)|"
                         r"next week|the weekend|(on )?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
                         r"in [A-Z][\w.' ,-]*)\W*(then)?\W*$", re.I)


def weather_request(text, home_city="", followup=False):
    if not WEATHER_RE.search(text) and not (followup and FOLLOWUP_RE.search(text)):
        return None
    m = PLACE_RE.search(text)
    place = m.group(1).strip(" ,") if m else home_city
    if not place:
        return None
    return place, next((d for r, d in DAYS_RE if r.search(text)), 1)


HOME = "Portland, Oregon"
WX = ("Right now it's 47 degrees and cloudy in Portland, wind 6 miles per hour from the south. "
      "This afternoon it should be overcast with a high of 52.")
AFTER = [("what's the weather like", WX)]  # conversation where the last answer was a forecast

# (conversation before, message, needs weather, day label or None, place label or None)
# day: 1 = now/today, 2 = tomorrow involved, 7 = a week/weekend
CASES = [
    # --- plain weather questions
    ([], "what's the weather", True, 1, ""),
    ([], "will it rain today", True, 1, ""),
    ([], "what's the forecast for tomorrow", True, 2, ""),
    ([], "how cold is it outside", True, 1, ""),
    ([], "is it going to snow this weekend", True, 7, ""),
    ([], "what's the weather in Chicago", True, 1, "Chicago"),
    ([], "how windy is it", True, 1, ""),
    ([], "do I need an umbrella", True, 1, ""),
    # --- weather without a weather word
    ([], "would this afternoon be a good time to ride my bike", True, 1, ""),
    ([], "should I bring a jacket", True, 1, ""),
    ([], "is it a good day to mow the lawn", True, 1, ""),
    ([], "can I hang laundry outside today", True, 1, ""),
    ([], "do I need gloves for my ride tomorrow morning", True, 2, ""),
    ([], "is it nice enough to eat on the patio tonight", True, 1, ""),
    ([], "should I wash the car this weekend", True, 7, ""),
    ([], "is it a good time to go for a run", True, 1, ""),
    # --- follow-ups after a weather answer
    (AFTER, "what about tomorrow", True, 2, ""),
    (AFTER, "what about tomorrow morning", True, 2, ""),
    (AFTER, "how about wind?", True, 1, ""),
    (AFTER, "which direction?", True, 1, ""),
    (AFTER, "and what about humidity", True, 1, ""),
    (AFTER, "how about in Chicago", True, 1, "Chicago"),
    (AFTER, "should I ride my bike", True, 1, ""),
    (AFTER, "do I need gloves", True, 1, ""),
    (AFTER, "and for the weekend?", True, 7, ""),
    # --- not about the weather
    ([], "what time is it", False, None, None),
    ([], "set a timer for ten minutes", False, None, None),
    ([], "play some jazz", False, None, None),
    ([], "what's two hundred times fifteen", False, None, None),
    ([], "how do I fix a bike chain", False, None, None),
    ([], "is the garage door open", False, None, None),
    ([], "tell me a joke", False, None, None),
    ([], "who wrote Pride and Prejudice", False, None, None),
    ([], "what's the capital of France", False, None, None),
    ([], "how many days until Christmas", False, None, None),
    ([], "remind me to ride my bike on Saturday", False, None, None),
    ([], "what bike should I buy for gravel riding", False, None, None),
    ([], "what's the price of 12 Oak Street", False, None, None),
    # --- follow-ups after a weather answer that are not about the weather
    (AFTER, "thanks", False, None, None),
    (AFTER, "set a timer for five minutes", False, None, None),
    (AFTER, "what time is it", False, None, None),
    (AFTER, "play some music", False, None, None),
    (AFTER, "how are you", False, None, None),
    # --- after a non-weather answer
    ([("what's the capital of France", "Paris.")], "what about Germany", False, None, None),
    ([("tell me about riding in the rain", "Wet roads reduce grip, so brake earlier.")], "what tyres are best", False, None, None),
]

SCHEMA = {"type": "object", "properties": {"needs_weather": {"type": "boolean"}, "days": {"type": "integer"},
                                           "place": {"type": "string"}},
          "required": ["needs_weather", "days", "place"]}
PROMPT = ("A voice assistant can look up the current weather and forecast. Decide whether the user's LAST message needs "
          "that lookup to be answered. Use the earlier messages for context: a follow-up such as \"and tomorrow?\" or "
          "\"which direction?\" after a weather answer is about the weather, and so is a question about whether "
          "conditions suit an activity or clothing. Anything else (time, timers, music, facts, prices, bike repair, "
          "reminders, thanks) is not.\n"
          "needs_weather: true or false. days: 1 for now or today, 2 if tomorrow is involved, up to 7 for a week or "
          "weekend. place: a city only if the user names one, otherwise an empty string.\n\n"
          "Conversation so far:\n{context}\n\nLast message from the user: {text}")


def context(pairs):
    return "\n".join(f"user: {u}\nassistant: {a}" for u, a in pairs) or "(none)"


def route_w(pairs, text):
    req = weather_request(text, HOME, followup=bool(pairs) and pairs[-1][1] == WX)
    return (True, req[1], "") if req else (False, 0, "")


def make_router(llm):
    def route_r(pairs, text):
        t0 = time.time()
        history = [m for u, a in pairs for m in ({"role": "user", "content": u}, {"role": "assistant", "content": a})]
        r = _route.ask(llm, history, text)  # arm R is the shared prompt the assistant uses
        route_r.times.append(time.time() - t0)
        return r["needs_weather"], r["days"], r["place"]
    route_r.times = []
    return route_r


def score(route, runs):
    n = right = fp = neg = day_n = day_ok = place_n = place_ok = 0
    misses = []
    for pairs, text, want, day, place in CASES:
        for _ in range(runs):
            got, got_day, got_place = route(pairs, text)
            n += 1
            right += got == want
            if not want:
                neg += 1
                fp += got
            if got != want:
                misses.append(f"{'MISSED' if want else 'FALSE ALARM'}: {text!r}")
            if want and got and day is not None:
                day_n += 1
                day_ok += (got_day == day) or (day == 7 and got_day >= 5) or (day == 2 and got_day >= 2)
            if want and got and place is not None:
                place_n += 1
                place_ok += (place.lower() in got_place.lower()) if place else got_place == ""
    return {"acc": right / n, "fp": fp / max(neg, 1), "day": day_ok / max(day_n, 1), "place": place_ok / max(place_n, 1),
            "n": n, "misses": sorted(set(misses))}


def main():
    runs = int(next((a.split("=")[1] for a in sys.argv[1:] if a.startswith("--runs=")), 3))
    s = config.load()
    llm = LLM(s.model, s.ollama_url, s.num_ctx)
    llm.warm()
    router = make_router(llm)
    w, r = score(route_w, 1), score(router, runs)
    for name, x in (("W (word list)", w), ("R (model)", r)):
        print(f"{name:14s} accuracy {x['acc']:.0%}  false alarms {x['fp']:.0%}  day {x['day']:.0%}  place {x['place']:.0%}"
              f"  ({x['n']} calls)")
        for m in x["misses"]:
            print("   ", m)
    t = router.times
    med, p90 = statistics.median(t), sorted(t)[int(len(t) * 0.9)]
    print(f"R latency: median {med:.2f}s, p90 {p90:.2f}s over {len(t)} calls")
    gates = {"G1 accuracy>=95%": r["acc"] >= .95, "G2 false alarms<=5%": r["fp"] <= .05, "G3 >= word list": r["acc"] >= w["acc"],
             "G4 day>=90%, place 100%": r["day"] >= .9 and r["place"] == 1.0, "G5 latency": med <= 1.0 and p90 <= 2.0}
    for g, ok in gates.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {g}")
    print("VERDICT:", "PASS" if all(gates.values()) else "FAIL (the word list stays)")


if __name__ == "__main__":
    main()
