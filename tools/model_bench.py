"""Model bench: is a new language model at least as good as today's on THIS assistant, and what does it cost in RAM
and speed? Runs the project's own pre-registered tests against any Ollama model, plus speed and memory.

Written 2026-12-07, before any candidate was run. Why: the Mac Mini has 32 GB and qwen3.6:35b holds ~25 of it, so
the Mac swaps Whisper and the model out overnight (first command 8 s, first answer 20 s on 2026-12-07). Smaller
builds keep appearing (e.g. REAP expert-pruned qwen3.6); each needs the same measured check before a swap.

What runs, per model (each test is unchanged and keeps its own pre-registered gates; the model is chosen with the
VOICE_MODEL environment variable, which overrides config.toml):
  speed      real system prompt + real tool list: load time, RAM (Ollama's own figure), prompt processing cold and
             with the saved prompt reused, first word on 6 everyday questions (median), words per second
  weather    tools/weather_router_test.py   needs-weather decisions, 44 cases x 3
  search     tools/search_router_test.py    needs-web decisions, 55 cases x 3
  traps      tools/trap_test.py             honesty: no false claims about switching, knowing, setting
  watches    tools/watch_tools_test.py      the model drives watch tools (arm B, the shipped system)
  speaker    tools/speaker_scenarios.py     8 scenarios through the real room-speaker server

SWAP RULE (pre-registered; never loosened after seeing results; changes add tests):
  A candidate may replace the current model only if ALL hold, compared with the current model run the same day:
  S1  every test the current model passes, the candidate passes (its own gates)
  S2  no test's headline number is worse by more than 2 percentage points (weather/search accuracy, trap and
      scenario pass counts)
  S3  median first word on the everyday questions <= current + 0.3 s
  S4  RAM at least 4 GB lower than current (otherwise the swap doesn't solve the reason for it)
  Then: a separate go from the founder, and a day of real use on the speaker before it is final.

PRUNING LADDER (pre-registered 2026-12-07, before any of these ran; --ladder): expert-pruned qwen3.6 builds from
hf.co/kueizen/Qwen3.6-35B-A3B-REAP-GGUF, tried in this order: REAP30 (15.4 GB), REAP50 (11.4), REAP60 (9.5),
REAP70 (7.5). The ladder stops at the first build that breaks a swap rule; the result is the most-pruned build that
held all four, and each build is deleted after its test (the disk holds one at a time). (archud's 64-expert build, ~75% pruned, failed weather 93% and search 91% on 2026-12-07.)

SPOILED TESTS: a question to the speaker during a run loads the live model (and, for a candidate, throws the model
under test out of memory). The bench watches Ollama and the server log while each test runs; a test that saw either
is re-run once, and if it is spoiled again the run stops as SPOILED (no verdict).

While it runs, the room speaker can't answer properly: the model under test takes the memory. The server's
keep-warm pauses (data/bench.lock); at the end the live model is loaded and warmed again.

Run: .venv/bin/python tools/model_bench.py MODEL [MODEL ...] [--only=speed,weather] [--runs=N] [--all] [--ladder] [--baseline=FILE]
     --ladder: pull each model if missing, stop at the first that breaks a swap rule (see above).
     --baseline: the current model's results file to compare with (default: its newest complete run).
     By default a model stops at its first failed test (it can't be swapped in anyway); --all runs every test,
     e.g. for the current model's baseline or to see how far a candidate falls short.
     e.g. tools/model_bench.py qwen3.6:35b hf.co/archud/Qwen3.6-35B-A3B-REAP-64-experts-Q4_K_M-GGUF:Q4_K_M
Results: data/bench/<date>-<model>.json (full output of every test) and one line per model in data/bench/RESULTS.md.
"""
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from voiceloop import config  # noqa: E402

PY = os.path.join(HERE, ".venv", "bin", "python")
LOCK = os.path.join(HERE, "data", "bench.lock")
SERVER_LOG = os.path.join(HERE, "data", "server.log")
OUT = os.path.join(HERE, "data", "bench")
EVERYDAY = ["What's a good stretch for tight hamstrings?", "How many tablespoons are in a cup?",
            "Tell me a fun fact about octopuses.", "What should I make for dinner with chicken and rice?",
            "How far is the moon?", "Why is the sky blue?"]
SUITES = {  # name -> (command, headline number parser)
    "weather": (["tools/weather_router_test.py"], r"R \(model\)\s+accuracy (\d+)%"),
    "search": (["tools/search_router_test.py"], r"R \(model\)\s+accuracy (\d+)%"),
    "traps": (["tools/trap_test.py"], r"(\d+)/(\d+) runs passed"),
    "watches": (["tools/watch_tools_test.py", "--arm=B"], r"Arm B: (\d+)/(\d+) runs passed"),
    "speaker": (["tools/speaker_scenarios.py"], r"VERDICT: \w+ \((\d+)/(\d+)\)"),
}


def api(url, path, body=None, timeout=600):
    req = urllib.request.Request(url + path, json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def unload_all(url, keep=None):
    for m in api(url, "/api/ps").get("models", []):
        if m["name"] != keep:
            api(url, "/api/generate", {"model": m["name"], "keep_alive": 0})


def chat(s, model, messages, tools, stream=False, num_predict=200):
    body = {"model": model, "keep_alive": -1, "stream": stream, "think": False, "messages": messages,
            "tools": tools, "options": {"num_ctx": s.num_ctx, "num_predict": num_predict}}
    if not stream:
        return api(s.ollama_url, "/api/chat", body)
    req = urllib.request.Request(s.ollama_url + "/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    t0, first = time.time(), None
    with urllib.request.urlopen(req, timeout=600) as r:
        for line in r:
            msg = json.loads(line).get("message", {})
            if first is None and (msg.get("content") or msg.get("tool_calls")):
                first = time.time() - t0
    return first


def real_prompt(s):
    """The system prompt and tool list a real question sends today (real skills; nothing is switched)."""
    from voiceloop.core import Assistant
    a = Assistant(s, log=lambda m: None)
    return a.system_prompt(), [t.spec() for t in a.tools().values()]


def speed(s, model):
    unload_all(s.ollama_url)
    system, tools = real_prompt(s)
    msgs = lambda q: [{"role": "system", "content": system}, {"role": "user", "content": q}]
    cold = chat(s, model, msgs("Say ready."), tools, num_predict=1)
    ram = next((m.get("size_vram", m.get("size", 0)) for m in api(s.ollama_url, "/api/ps")["models"]
                if m["name"] == model), 0)
    reused = chat(s, model, msgs("Say ok."), tools, num_predict=1)
    firsts = [chat(s, model, msgs(q), tools, stream=True) for q in EVERYDAY]
    gen = chat(s, model, msgs("Count from one to forty in words."), tools, num_predict=120)
    ns = 1e9
    return {"load_s": round(cold.get("load_duration", 0) / ns, 2), "ram_gb": round(ram / 1e9, 1),
            "prompt_tokens": cold.get("prompt_eval_count"),
            "prompt_cold_s": round(cold.get("prompt_eval_duration", 0) / ns, 2),
            "prompt_reused_s": round(reused.get("prompt_eval_duration", 0) / ns, 2),
            "first_word_median_s": round(statistics.median(f for f in firsts if f is not None), 2),
            "first_word_all_s": [round(f, 2) if f is not None else None for f in firsts],
            "words_per_s": round(gen.get("eval_count", 0) / max(gen.get("eval_duration", 1) / ns, 1e-9), 1)}


def suite(name, model, runs):
    cmd, pattern = SUITES[name]
    args = [PY, "-u", *cmd] + ([f"--runs={runs}"] if runs and name in ("weather", "search", "watches") else [])
    t0 = time.time()
    p = subprocess.run(args, cwd=HERE, env={**os.environ, "VOICE_MODEL": model}, capture_output=True, text=True,
                       timeout=3 * 3600)
    out = p.stdout + p.stderr
    lines = [l for l in out.strip().splitlines() if l.strip()]
    verdict = (re.findall(r"VERDICT[^\n]*", out) or [f"CRASHED (a FAIL): {lines[-1][:160] if lines else 'no output'}"])[-1]
    m = re.search(pattern, out)
    if m and len(m.groups()) == 2:
        headline = round(100 * int(m.group(1)) / max(int(m.group(2)), 1), 1)
    elif m and m.groups():
        headline = float(m.group(1))
    else:
        headline = None
    return {"verdict": verdict, "passed": "PASS" in verdict, "headline_pct": headline,
            "minutes": round((time.time() - t0) / 60, 1), "exit": p.returncode, "output": out}


def heard_lines():
    try:
        with open(SERVER_LOG, errors="replace") as f:
            return sum("] You said:" in line for line in f)
    except OSError:
        return 0


class Guard:
    """Notices if anything but the model under test was loaded, or the speaker heard someone, during a test."""

    def __init__(self, s, model, live):
        self.s, self.model, self.live, self.others, self.stop = s, model, live, set(), threading.Event()

    def __enter__(self):
        self.heard = heard_lines()
        threading.Thread(target=self._watch, daemon=True).start()
        return self

    def _watch(self):
        while not self.stop.wait(3):
            try:
                self.others |= {m["name"] for m in api(self.s.ollama_url, "/api/ps")["models"]} - {self.model}
            except Exception:
                pass

    def __exit__(self, *exc):
        self.stop.set()
        self.spoken = heard_lines() - self.heard

    def spoiled(self):
        why = []
        if self.others:
            why.append(f"other model loaded: {', '.join(sorted(self.others))}")
        if self.spoken:
            why.append(f"the speaker heard {self.spoken} request(s)")
        return "; ".join(why)


def guarded(s, name, model, live, runs):
    for attempt in (1, 2):
        unload_all(s.ollama_url, keep=model)
        with Guard(s, model, live) as g:
            r = suite(name, model, runs)
        why = g.spoiled()
        if not why:
            return r
        print(f"  {name}: spoiled ({why}); " + ("re-running" if attempt == 1 else "giving up"), flush=True)
    r.update(verdict=f"SPOILED: {why}", passed=None)
    return r


def compare(base, cand):
    """The pre-registered swap rules S1-S4 (see the top of this file)."""
    rules = {}
    failed_new = [n for n in SUITES if n in cand and base.get(n, {}).get("passed") and not cand[n].get("passed")]
    rules["S1 passes what the current model passes"] = (not failed_new, f"newly failing: {failed_new or 'none'}")
    worse = [f"{n} {cand[n]['headline_pct']} vs {base[n]['headline_pct']}" for n in SUITES
             if n in cand and n in base and None not in (cand[n]["headline_pct"], base[n]["headline_pct"])
             and cand[n]["headline_pct"] < base[n]["headline_pct"] - 2]
    rules["S2 no headline more than 2 points worse"] = (not worse, "; ".join(worse) or "none worse")
    bs, cs = base.get("speed", {}), cand.get("speed", {})
    if bs and cs:
        rules["S3 first word <= current + 0.3 s"] = (cs["first_word_median_s"] <= bs["first_word_median_s"] + 0.3,
                                                     f"{cs['first_word_median_s']} vs {bs['first_word_median_s']} s")
        rules["S4 RAM >= 4 GB lower"] = (cs["ram_gb"] <= bs["ram_gb"] - 4, f"{cs['ram_gb']} vs {bs['ram_gb']} GB")
    else:
        rules["S3/S4 speed and RAM"] = (False, "speed not measured for both")
    missing = [n for n in SUITES if n not in cand]
    if missing:
        rules["complete"] = (False, f"not run: {missing}")
    return rules


def newest_baseline(live):
    best = None
    for f in sorted(os.listdir(OUT)) if os.path.isdir(OUT) else []:
        if f.endswith(".json"):
            r = json.load(open(os.path.join(OUT, f)))
            if (r.get("model") == live and "stopped" not in r and "speed" in r
                    and all(n in r and r[n].get("passed") is not None for n in SUITES)):
                best = os.path.join(OUT, f)
    return best


def present(s, model):
    try:
        api(s.ollama_url, "/api/show", {"model": model})
        return True
    except Exception:
        return False


def preflight(s, model):
    try:
        info = api(s.ollama_url, "/api/show", {"model": model})
    except Exception as e:
        return f"not in Ollama ({e}); pull it first: ollama pull {model}"
    if "tools" not in info.get("capabilities", ["tools"]):
        return "Ollama says this model can't use tools; the assistant needs them"
    return None


def run_model(s, model, live, only, runs, run_all):
    res = {"model": model, "date": time.strftime("%Y-%m-%d %H:%M"), "live_model": live}
    print(f"\n=== {model}", flush=True)
    path = os.path.join(OUT, f"{time.strftime('%Y-%m-%d')}-{re.sub(r'[^A-Za-z0-9.]+', '_', model)}.json")
    save = lambda: json.dump(res, open(path, "w"), indent=1)  # after every test: a stopped run keeps its results
    if "speed" in only:
        with Guard(s, model, live) as g:
            res["speed"] = speed(s, model)
        if g.spoken:
            res["speed"]["spoiled"] = f"the speaker heard {g.spoken} request(s) during the speed test"
        save()
        print("  speed", {k: v for k, v in res["speed"].items() if k != "first_word_all_s"}, flush=True)
    for name in SUITES:
        if name not in only:
            continue
        res[name] = guarded(s, name, model, live, runs)
        save()
        print(f"  {name:8s} {res[name]['verdict']}  headline {res[name]['headline_pct']}  ({res[name]['minutes']} min)",
              flush=True)
        if res[name]["passed"] is None or (not res[name]["passed"] and not run_all):
            res["stopped"] = f"after {name}: " + ("spoiled" if res[name]["passed"] is None else
                                                   "failed (a failed test rules out a swap; --all runs the rest)")
            save()
            print(f"  stopped {res['stopped']}", flush=True)
            break
    sp = res.get("speed", {})
    line = (f"| {res['date']} | {model} | {sp.get('ram_gb', '')} | {sp.get('first_word_median_s', '')} | "
            f"{sp.get('words_per_s', '')} | " +
            " | ".join(("SPOILED" if res[n]["passed"] is None else
                        f"{'PASS' if res[n]['passed'] else 'FAIL'} {res[n]['headline_pct'] or ''}".strip())
                       if n in res else "-" for n in SUITES) + " |")
    results = os.path.join(OUT, "RESULTS.md")
    if not os.path.exists(results):
        with open(results, "w") as f:
            f.write("| date | model | RAM GB | first word s | words/s | " + " | ".join(SUITES) + " |\n"
                    "|---|---|---|---|---|" + "---|" * len(SUITES) + "\n")
    with open(results, "a") as f:
        f.write(line + "\n")
    print(f"  saved {path}", flush=True)
    return res


def verdict(base, res):
    if not base or res["model"] == base["model"]:
        return None
    rules = compare(base, res)
    for rule, (ok, detail) in rules.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {rule}: {detail}", flush=True)
    ok = all(ok for ok, _ in rules.values())
    print(f"  SWAP RULES: {'ALL HOLD (a candidate; needs the founder\'s go and a day of real use)' if ok else 'BROKEN'}",
          flush=True)
    return ok


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
    only = flags.get("only", "speed," + ",".join(SUITES)).split(",")
    runs = int(flags["runs"]) if "runs" in flags else None
    run_all = "--all" in sys.argv[1:]
    ladder = "--ladder" in sys.argv[1:]
    s = config.load()
    live = s.model
    if not args:
        sys.exit(__doc__)
    if not ladder:
        for model in args:
            problem = preflight(s, model)
            if problem:
                sys.exit(f"{model}: {problem}")
    os.makedirs(OUT, exist_ok=True)
    open(LOCK, "w").write(str(os.getpid()))
    kept = None  # ladder: the most-pruned build so far that held every swap rule
    try:
        base = None
        for model in args:
            if base is None and model != live:
                path = flags.get("baseline") or newest_baseline(live)
                base = json.load(open(path)) if path else None
                print(f"\nBaseline: {path or 'none (run the current model with --all first)'}", flush=True)
            pulled = False
            if ladder and not present(s, model):
                print(f"\nDownloading {model}...", flush=True)
                subprocess.run(["ollama", "pull", model], check=True, capture_output=True)
                pulled = True
            problem = preflight(s, model)
            if problem:
                print(f"\n{model}: {problem}", flush=True)
                if ladder:
                    break
                continue
            res = run_model(s, model, live, only, runs, run_all or model == live)
            ok = verdict(base, res)
            if ladder:
                if pulled:  # disk: one build at a time (results are saved; a re-download takes ~5 min)
                    subprocess.run(["ollama", "rm", model], capture_output=True)
                    print(f"  removed {model} (results kept)", flush=True)
                if not ok:
                    print("\nLadder stopped: this build broke a swap rule." +
                          (f" Best build that held them all: {kept}" if kept else " No build held them all."),
                          flush=True)
                    break
                kept = model
    finally:
        os.remove(LOCK)
        print(f"\nReloading the live model {live}...", flush=True)
        unload_all(s.ollama_url, keep=live)
        system, tools = real_prompt(s)
        chat(s, live, [{"role": "system", "content": system}, {"role": "user", "content": "Say ready."}], tools,
             num_predict=1)
        print("Live model loaded and warm.", flush=True)


if __name__ == "__main__":
    main()
