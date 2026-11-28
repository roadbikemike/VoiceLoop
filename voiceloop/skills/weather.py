"""Weather from Open-Meteo (free, no key). The place name goes to Open-Meteo."""
import json
import re
import time
import urllib.parse
import urllib.request

from ..base import Skill, Tool

WEATHER_CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
                 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
                 65: "heavy rain", 66: "freezing rain", 67: "heavy freezing rain", 71: "light snow", 73: "snow",
                 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers", 82: "heavy showers",
                 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms", 96: "thunderstorms with hail",
                 99: "thunderstorms with heavy hail"}


def _get_json(url, params):
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=10) as r:
        return json.load(r)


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
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"})
    c, d = w["current"], w["daily"]
    out = [f"{place['name']}, {place.get('admin1', '')}, {place.get('country', '')}. Now: "
           f"{c['temperature_2m']:.0f}F (feels {c['apparent_temperature']:.0f}F), "
           f"{WEATHER_CODES.get(c['weather_code'], 'unknown')}, wind {c['wind_speed_10m']:.0f} mph."]
    for i, day in enumerate(d["time"]):
        out.append(f"{day}: {WEATHER_CODES.get(d['weather_code'][i], 'unknown')}, high {d['temperature_2m_max'][i]:.0f}F, "
                   f"low {d['temperature_2m_min'][i]:.0f}F, rain chance {d['precipitation_probability_max'][i]}%.")
    return " ".join(out)


WEATHER_RE = re.compile(r"\b(weather|forecast|temperature|rain(ing|y)?|snow(ing)?|wind(y)?|sunny|cold|hot|"
                        r"umbrella|jacket)\b", re.I)
PLACE_RE = re.compile(r"\b(?:in|for|at|near)\s+([A-Z][\w.'-]*(?:[ ,]+[A-Z][\w.'-]*)*)")
DAYS_RE = [(re.compile(r"\b(this week|next week|week|weekend|next few days|coming days)\b", re.I), 7),
           (re.compile(r"\b(tomorrow|tonight)\b", re.I), 2)]


FOLLOWUP_RE = re.compile(r"^\W*(and|so|ok(ay)?|what|how)?\W*(about|for|is it|will it be|'s it)?\W*(like\W*)?"
                         r"(tomorrow|tonight|today|this (afternoon|evening|weekend|week)|next week|the weekend|"
                         r"(on )?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)|in [A-Z][\w.' ,-]*)"
                         r"\W*(then)?\W*$", re.I)


def weather_request(text, home_city="", followup=False):
    """(location, days) when the question is about the weather and a place is known, else None.
    followup: the last answer was a forecast, so a bare "how about tomorrow?" or "and in Chicago?" counts too."""
    if not WEATHER_RE.search(text) and not (followup and FOLLOWUP_RE.search(text)):
        return None
    m = PLACE_RE.search(text)
    place = m.group(1).strip(" ,") if m else home_city
    if not place:
        return None
    days = next((d for r, d in DAYS_RE if r.search(text)), 1)
    return place, days


def last_tool(turn):
    """The tool used for the previous answer in this conversation, if any."""
    h = turn.conversation.history[:-1]  # the last entry is this question
    for m in reversed(h):
        if m["role"] == "tool":
            return m.get("tool_name")
        if m["role"] == "user":
            return None
    return None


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
        """The model (thinking off) often answers weather from thin air instead of calling the tool, so a
        weather question with a known place fetches the forecast first and hands it over."""
        req = weather_request(turn.text, self.ctx.settings.home_city, followup=last_tool(turn) == "get_weather")
        if not req or "home_state" in turn.tools_used:  # the home's own sensors answer "temperature outside"
            return
        args = {"location": req[0], "days": req[1]}
        turn.say("Let me check.")
        started = time.time()
        try:
            result = get_weather(**args)
        except Exception as e:
            result = f"get_weather failed: {e}"
        self.ctx.log(f"[get_weather (auto): {json.dumps(args)}] ({time.time() - started:.1f}s)")
        turn.add_tool_result("get_weather", args, result)


SKILL = Weather
