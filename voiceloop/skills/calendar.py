"""Dates and holidays, worked out in code. The model is bad at date arithmetic: asked "what holiday was two days
ago?" on Saturday Nov 28, 2026, it said Thanksgiving was Nov 27 (it was Thursday Nov 26). So every prompt carries a
small calendar: the days from a week ago to two weeks ahead with their holidays, plus the next holidays after that.
Holidays come from the `holidays` package (country set by `holiday_country`, default US)."""
import datetime as dt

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


class Calendar(Skill):
    name = "calendar"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.hols = Holidays(ctx.settings.holiday_country)

    def prompt(self):
        return calendar_text(dt.date.fromtimestamp(self.ctx.clock()), self.hols)


SKILL = Calendar
