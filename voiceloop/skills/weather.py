"""Weather from Open-Meteo (free, no key). The place name goes to Open-Meteo."""
import datetime as dt
import json
import re
import time
import urllib.parse
import urllib.request

from ..base import Skill, Tool
from ._route import decide

WEATHER_CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
                 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
                 65: "heavy rain", 66: "freezing rain", 67: "heavy freezing rain", 71: "light snow", 73: "snow",
                 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers", 82: "heavy showers",
                 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms", 96: "thunderstorms with hail",
                 99: "thunderstorms with heavy hail"}


def _get_json(url, params):
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=10) as r:
        return json.load(r)


def hourly_lines(w, now, hours):
    """"Hour by hour: 4 PM 49F wind 8 mph gusts 14 rain 3%; ..." every hour for 12 hours, then every 3, so a question about a
    time of day ("ok at 4pm?") has a figure to answer from (2026-12-02: without it the model made one up)."""
    h = w["hourly"]
    start = next((i for i, t in enumerate(h["time"]) if t >= now[:13] + ":00"), 0)
    parts = []
    steps = list(range(1, 13)) + list(range(15, hours + 1, 3))
    for i in (start + k for k in steps if start + k < len(h["time"])):
        t = dt.datetime.fromisoformat(h["time"][i])
        parts.append(f"{t:%a} {t.hour % 12 or 12} {'PM' if t.hour >= 12 else 'AM'} {h['temperature_2m'][i]:.0f}F, "
                     f"wind {h['wind_speed_10m'][i]:.0f} mph, gusts {h['wind_gusts_10m'][i]:.0f}, "
                     f"rain {h['precipitation_probability'][i]}%")
    return "Hour by hour: " + "; ".join(parts) + "." if parts else ""


def compass(degrees):
    """Where the wind comes from, as a word ("north", "south-west")."""
    names = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"]
    return names[int((float(degrees) + 22.5) // 45) % 8]


def get_weather(location, days=1):
    days = max(1, min(int(days or 1), 7))
    hits = _get_json("https://geocoding-api.open-meteo.com/v1/search", {"name": location.split(",")[0], "count": 5})
    if not hits.get("results"):
        return f"No place called {location} found."
    want = location.lower()
    place = next((h for h in hits["results"] if (h.get("admin1") or "").lower() in want
                  or (h.get("country") or "").lower() in want), hits["results"][0])
    w = _get_json("https://api.open-meteo.com/v1/forecast", {
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto", "forecast_days": days,
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,wind_direction_10m,"
                   "wind_gusts_10m,relative_humidity_2m,pressure_msl",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "wind_speed_10m_max,wind_gusts_10m_max,wind_direction_10m_dominant",
        "hourly": "temperature_2m,precipitation_probability,wind_speed_10m,wind_gusts_10m"})
    c, d = w["current"], w["daily"]
    out = [f"{place['name']}, {place.get('admin1', '')}, {place.get('country', '')}. Now: "
           f"{c['temperature_2m']:.0f}F (feels {c['apparent_temperature']:.0f}F), "
           f"{WEATHER_CODES.get(c['weather_code'], 'unknown')}, wind {c['wind_speed_10m']:.0f} mph "
           f"from the {compass(c['wind_direction_10m'])}, gusts {c['wind_gusts_10m']:.0f} mph, "
           f"humidity {c['relative_humidity_2m']:.0f}%, pressure {c['pressure_msl'] * 0.02953:.2f} inches of mercury."]
    for i, day in enumerate(d["time"]):
        out.append(f"{day}: {WEATHER_CODES.get(d['weather_code'][i], 'unknown')}, high {d['temperature_2m_max'][i]:.0f}F, "
                   f"low {d['temperature_2m_min'][i]:.0f}F, rain chance {d['precipitation_probability_max'][i]}%, "
                   f"wind up to {d['wind_speed_10m_max'][i]:.0f} mph from the {compass(d['wind_direction_10m_dominant'][i])}, "
                   f"gusts to {d['wind_gusts_10m_max'][i]:.0f} mph.")
    out.append(hourly_lines(w, c["time"], 24 if days == 1 else 48))
    return " ".join(out)


PLACE_RE = re.compile(r"\b(?:in|for|at|near)\s+([A-Z][\w.'-]*(?:[ ,]+[A-Z][\w.'-]*)*)")



class Weather(Skill):
    name = "weather"

    def enabled(self):
        return self.ctx.settings.use_tools

    def tools(self):
        return [Tool("get_weather", "Current weather and daily forecast for a place. Prefer this over web search "
                     "for weather.",
                     {"type": "object", "required": ["location"], "properties": {
                         "location": {"type": "string",
                                      "description": "City, optionally with state or country, e.g. 'Denver, Colorado'"},
                         "days": {"type": "integer", "description": "Days of forecast, 1-7 (1 = today)"}}},
                     get_weather)]

    def before_llm(self, turn):
        """The model (thinking off) never calls get_weather by itself (0 of 24 turns, 2026-12-02), so a small model
        call decides whether this message needs the weather; if so the forecast is fetched first and handed over."""
        if "home_state" in turn.tools_used:  # the home's own sensors answer "temperature outside"
            return
        decision = decide(turn)
        if not decision or not decision["needs_weather"]:
            return
        place = decision["place"] or self.ctx.settings.home_city
        if not place:  # no place named and none saved: the model asks which
            return
        args = {"location": place, "days": decision["days"]}
        turn.say("Let me check.")
        started = time.time()
        try:
            result = get_weather(**args)
        except Exception as e:
            result = f"get_weather failed: {e}"
        self.ctx.log(f"[get_weather (auto): {json.dumps(args)}] ({time.time() - started:.1f}s)")
        turn.add_tool_result("get_weather", args, result)


SKILL = Weather
