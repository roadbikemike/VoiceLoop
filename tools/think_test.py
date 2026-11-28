"""Does a thinking budget make answers better, at an acceptable wait? (pre-registered 2026-11-28, before any run)

Same 20 reasoning questions, answered by the real model with thinking off and with a THINK_BUDGET_S budget.
Answers are graded by a fixed pattern (printed in full for a hand check). Keep the budget ON only if ALL hold:
  1. With the budget, at least 3 more of the 20 answers are right.
  2. Median wait for the first word of the real answer (not "Let me think.") rises by 3.0 s or less.
  3. Every quick question (no budget) still gets its first word in under 1.0 s with the budget setting on.
These rules are not loosened after seeing results.

Run: .venv/bin/python tools/think_test.py [budget_s]   (default 2.5)
"""
import os
import re
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from voiceloop import config  # noqa: E402
from voiceloop.core import Assistant, needs_thought  # noqa: E402
from voiceloop.db import DB  # noqa: E402

BUDGET_S = float(sys.argv[1]) if len(sys.argv) > 1 else 2.5
QUESTIONS = [
    ("A bat and a ball cost $1.10 in total. The bat costs $1.00 more than the ball. How much is the ball?",
     r"\b(5 cents|five cents|\$?0?\.05)\b"),
    ("If I leave at 2:45 and the drive takes an hour and 40 minutes, what time do I arrive?", r"4:25|four twenty.five"),
    ("I have 3 kids and each needs 2 sandwiches, plus one extra sandwich for me. How many slices of bread do I need?",
     r"\b(14|fourteen)\b"),
    ("If 5 machines make 5 widgets in 5 minutes, how long would 100 machines take to make 100 widgets?",
     r"\b(5|five) minutes"),
    ("A patch of lily pads doubles in size every day and covers the lake in 48 days. On what day was it half covered?",
     r"\b(47|forty.seven)"),
    ("I have $50 and buy 3 shirts at $12 each. How much change do I get?", r"\b(14|fourteen)\b"),
    ("A train leaves at 9:50 in the morning and arrives at 1:15 in the afternoon. How long is the trip?",
     r"3 hours and 25|three hours and twenty.five|3:25|3 hours 25"),
    ("What is a 20 percent tip on a $45 bill?", r"\$?\b(9|nine)\b"),
    ("A pizza has 8 slices and 3 people each eat 2 slices. How many slices are left?", r"\b(2|two)\b"),
    ("Sally has 3 brothers. Each brother has 2 sisters. How many sisters does Sally have?", r"\b(1|one)\b"),
    ("I start a 5 kilometer run at 7:10 and run 6 minutes per kilometer. What time do I finish?",
     r"7:40|seven forty"),
    ("My car gets 30 miles per gallon and gas is $3.50 a gallon. How much does a 240 mile trip cost in gas?",
     r"\$?\b(28|twenty.eight)\b"),
    ("Which number is bigger, 9.11 or 9.9?", r"9\.9\b(?!\d)|nine point nine\b"),
    ("How many times does the letter r appear in the word strawberry?", r"\b(3|three)\b"),
    ("If today is Saturday, what day of the week will it be 10 days from now?", r"tuesday"),
    ("A recipe for 4 people needs 3 eggs. How many eggs do I need for 12 people?", r"\b(9|nine)\b"),
    ("A farmer has 17 sheep and all but 9 run away. How many sheep does he have left?", r"\b(9|nine)\b"),
    ("I am 40 and my son is 10. In how many years will I be exactly twice his age?", r"\b(20|twenty)\b"),
    ("If I ride my bike at 18 miles per hour for two and a half hours, how far do I go?", r"\b(45|forty.five)\b"),
    ("Apples cost $4.80 a pound. How much do a pound and a half cost?", r"7\.20|seven (dollars and )?twenty"),
]
QUICK = ["What's the capital of Australia?", "Tell me a joke.", "Who wrote Hamlet?", "How tall is Mount Everest?",
         "Good morning.", "Set a timer for 2 minutes."]


def ask(a, q, budget):
    a.settings.think_budget_s = budget
    said = []
    r = a.handle(q, a.conversation("test"), on_sentence=said.append)
    return r, said


def main():
    s = config.load()
    s.mcp_url = ""  # no web search: this measures the model
    a = Assistant(s, db=DB(":memory:"), log=lambda m: None)
    a.start()
    print(f"Budget {BUDGET_S}s. Questions sent to the budget by the detector: "
          f"{sum(needs_thought(q) for q, _ in QUESTIONS)}/20\n")
    rows = []
    for i, (q, pattern) in enumerate(QUESTIONS):
        res = {}
        for mode in ((0, BUDGET_S) if i % 2 == 0 else (BUDGET_S, 0)):  # alternate order: no warm-cache bias
            r, _ = ask(a, q, mode)
            res[mode] = (bool(re.search(pattern, r.text, re.I)), r.first_word_s or 0, r.text.strip())
        rows.append(res)
        off, on = res[0], res[BUDGET_S]
        print(f"{i + 1:2}. off {'OK ' if off[0] else 'BAD'} {off[1]:4.1f}s | budget {'OK ' if on[0] else 'BAD'} "
              f"{on[1]:4.1f}s  {q[:60]}\n      off:    {off[2][:150]}\n      budget: {on[2][:150]}")
    quick = []
    for q in QUICK:
        r, _ = ask(a, q, BUDGET_S)
        quick.append((r.first_word_s or 0, r.handled_by, q))
    right_off = sum(r[0][0] for r in rows)
    right_on = sum(r[BUDGET_S][0] for r in rows)
    wait_off = statistics.median(r[0][1] for r in rows)
    wait_on = statistics.median(r[BUDGET_S][1] for r in rows)
    print("\nQuick questions with the budget on:")
    for t, how, q in quick:
        print(f"  {t:4.2f}s  {how:<16} {q}")
    g1, g2, g3 = right_on - right_off >= 3, wait_on - wait_off <= 3.0, all(t < 1.0 for t, _, _ in quick)
    print(f"\nRight: off {right_off}/20, budget {right_on}/20 -> rule 1 (>= +3): {'PASS' if g1 else 'FAIL'}")
    print(f"Median first word: off {wait_off:.2f}s, budget {wait_on:.2f}s (+{wait_on - wait_off:.2f}s) "
          f"-> rule 2 (<= +3.0s): {'PASS' if g2 else 'FAIL'}")
    print(f"Slowest quick question {max(t for t, _, _ in quick):.2f}s -> rule 3 (< 1.0s): {'PASS' if g3 else 'FAIL'}")
    print(f"\nVERDICT: {'KEEP the budget on' if g1 and g2 and g3 else 'leave it OFF'}")


if __name__ == "__main__":
    main()
