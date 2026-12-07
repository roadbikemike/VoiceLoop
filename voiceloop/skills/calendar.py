"""Dates and holidays, worked out in code. The model is bad at date arithmetic: asked "what holiday was two days
ago?" on Saturday Nov 28, 2026, it said Thanksgiving was Nov 27 (it was Thursday Nov 26). So every prompt carries a
small calendar: the days from a week ago to two weeks ahead with their holidays, plus the next holidays after that.
Holidays come from the `holidays` package (country set by `holiday_country`, default US)."""
import datetime as dt
import re

import holidays

from ..base import Skill


class Holidays:
    def __init__(self, country="US"):
        cls = holidays.country_holidays(country).__class__
        self.country = country
        self.categories = tuple(c for c in ("public", "unofficial") if c in cls.supported_categories)
        self._years = {}

    def name(self, d):
        if d.year not in self._years:
            self._years[d.year] = holidays.country_holidays(self.country, years=d.year, categories=self.categories)
        return self._years[d.year].get(d, "")


def relative(n):
    return {0: "today", -1: "yesterday", 1: "tomorrow"}.get(n, f"{-n} days ago" if n < 0 else f"in {n} days")


def calendar_text(today, hols, back=7, ahead=14, upcoming=60):
    lines = []
    for n in range(-back, ahead + 1):
        d = today + dt.timedelta(days=n)
        h = hols.name(d)
        lines.append(f"- {d:%A %B} {d.day}, {d.year} ({relative(n)})" + (f": {h}" if h else ""))
    later = [today + dt.timedelta(days=n) for n in range(ahead + 1, upcoming + 1)]
    nxt = [f"{hols.name(d)} ({d:%A %B} {d.day}, in {(d - today).days} days)" for d in later if hols.name(d)]
    return ("Calendar (worked out exactly; use it for any date, weekday or holiday question instead of calculating):\n"
            + "\n".join(lines) + ("\nLater holidays: " + "; ".join(nxt) if nxt else ""))


MONTH_NAMES = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
               "november", "december"]
NOTE_DATE = re.compile(r"\b(" + "|".join(m[:3] for m in MONTH_NAMES) + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
                       r"(?:,?\s+(\d{4}))?\b", re.I)


def next_dates(notes, today):
    """Yearly dates in notes ("Sam's birthday is April 14th, 2009"), soonest first, worked out exactly.
    2026-11-30: asked whose birthday was next, the model named an April birthday and skipped a March one, then
    insisted March had passed; it also got an age one year short. Returns (next date, days away, note, years)."""
    found = []
    for note in notes:
        for m in NOTE_DATE.finditer(note):
            month = [x[:3] for x in MONTH_NAMES].index(m.group(1).lower()[:3]) + 1
            day, year = int(m.group(2)), m.group(3) and int(m.group(3))
            try:
                nxt = dt.date(today.year, month, day)
                if nxt < today:
                    nxt = dt.date(today.year + 1, month, day)
            except ValueError:  # Feb 29 or a bad day
                continue
            found.append((nxt, (nxt - today).days, note, nxt.year - year if year and year < nxt.year else None))
    return sorted(found)


def next_dates_text(notes, today):
    rows = next_dates(notes, today)
    if not rows:
        return ""
    lines = []
    for nxt, days, note, years in rows:
        span = "" if years is None else (f"; turns {years}" if re.search(r"birth|born", note, re.I)
                                         else f"; {years} years")
        lines.append(f"- {note}: next on {nxt:%A %B} {nxt.day}, {nxt.year} ({relative(days)}{span})")
    return ("Dates from the notes, soonest first (worked out exactly; use these for what's next, how long until, "
            "and ages instead of calculating):\n" + "\n".join(lines))


class Calendar(Skill):
    name = "calendar"
    prompt_changes = 1  # today's date (daily) and dates from notes

    def __init__(self, ctx):
        super().__init__(ctx)
        self.hols = Holidays(ctx.settings.holiday_country)

    def prompt(self):
        today = dt.date.fromtimestamp(self.ctx.clock())
        memory = self.ctx.skills.get("memory")
        notes = [f["text"] for f in memory.facts()] if memory else []
        return "\n\n".join(p for p in (calendar_text(today, self.hols), next_dates_text(notes, today)) if p)


SKILL = Calendar
