"""Home Assistant through its MCP server: read every exposed device, switch only the ones listed in `ha_writable`.

Measured 2026-11-28 with HA's MCP tools handed to the model (thinking off): 9/20 right. It said "the lights are
now off" when they weren't, filtered its own state lookups into "no devices found", and answered "temperature
outside" from the internet. So nothing here is left to the model:
- Reading: a question about the home gets the live state of every exposed device first (one call, ~0.02 s).
- Switching: code recognises "turn on/off <device>", calls Home Assistant directly, and reports what Home
  Assistant confirmed. The model is given no switching tools, so it cannot claim to have switched anything.
- Only devices named in `ha_writable` are ever switched; asking to switch anything else gets a polite no.
Setup: in Home Assistant add the "Model Context Protocol Server" integration, create a non-admin user, make a
long-lived token for it (saved in `ha_token_file`), expose devices on the "Expose to voice assistants" page, and set
`ha_url` to http://<home assistant>:8123/api/mcp/assist (device control only)."""
import json
import re
import threading
import time

from ..base import Notice, Skill
from ..mcp_client import MCPClient, ToolError
from .memory import explicit_request
from .weather import PLACE_RE

ON_RE = re.compile(r"\b(turn|switch|flip|put|power)\b[\w\s'-]*?\bon\b|\bon\s+(please|now)\b|\b(light|lights|lighting|lamp)s?\s+on\b|"
                   r"\bon\s+in the\b", re.I)
OFF_RE = re.compile(r"\b(turn|switch|flip|shut|power)\b[\w\s'-]*?\boff\b|\b(kill|cut)\b|\boff\s+(please|now)\b|"
                    r"\b(light|lights|lighting|lamp)s?\s+off\b|\boff\s+in the\b", re.I)
QUESTION_RE = re.compile(r"^\W*(is|are|was|were|did|does|do|what|which|how|any|has|have|should|shall|why|when|"
                         r"who|whose|where|must|may|might|(can|could|would|will) (i|we))\b", re.I)
ASKS_TO_ACT = re.compile(r"^\W*(can|could|would|will) you\b|\bplease\b", re.I)
# "don't turn off the lights", "never switch on the porch light": never a command
NEGATED = re.compile(r"\b(don'?t|do not|never|doesn'?t|does not|shouldn'?t|should not|no need to)\b", re.I)
# words that say the question is about the house even without a device name
HOME_WORDS = re.compile(r"\b(sensors?|motion|movement|moving|humid|humidity|temperature|temp|temps|pressure|barometer|"
                        r"inside|indoors|in the house|at home|devices?|switch(es)?|lights?|lamps?|porch|yard|garage|"
                        r"door|doors|window|windows|record(ing)?|camera)\b", re.I)
FORECAST_RE = re.compile(r"\b(forecast|tomorrow|tonight|week|weekend|rain|snow|wind|storm|weather)\b", re.I)
# "turn them back on" right after switching the kitchen lights means the kitchen lights
PRONOUN_RE = re.compile(r"\b(it|them|they|those|these|that)\b", re.I)
MUSIC_RE = re.compile(r"\b(music|volume|radio|station|song|songs)\b", re.I)  # sentences the radio skill checks
# The model has no switching tools, so a sentence saying something was switched is never true when the code
# didn't switch it (2026-11-30: "Turn them back on." -> "Kitchen lights are now on.", nothing was switched).
CLAIM_RE = re.compile(
    r"\b(i|i've|i have|i'll|i will|i've gone ahead and|i went ahead and)\s+(just\s+|now\s+)?"
    r"(turned|switched|flipped|shut|powered|turn|switch|flip|power|dimmed|dim)\b|"
    r"\b(is|are)\s+now\s+(on|off)\b|\bnow\s+(on|off)\s*([.!,]|$)|"
    r"\b(have|has)\s+(now\s+)?been\s+(turned|switched|shut|powered)\b", re.I)
# after a request to switch, even a plain "the kitchen lights are on" is a claim to have done it
STATE_CLAIM_RE = re.compile(r"\b(is|are)\s+(now\s+)?(on|off)\b|\b(turned|switched)\s+(on|off)\b", re.I)
STOP = {"the", "a", "an", "of", "in", "on", "off", "and", "my", "to", "relay", "plug", "smart",
        "back", "again", "please", "now"}  # "turn it back on" must not pick "Back Porch Motion"


# words in "can you turn the light on" that name nothing (words() already drops STOP and a final "s")
PLAIN_WORDS = {"turn", "switch", "flip", "put", "power", "shut", "kill", "cut", "light", "lamp", "lighting", "can",
               "could", "would", "will", "you", "u", "it", "i", "hey", "jarvi", "ok", "okay"}


def words(text):
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower())} - STOP


def parse_context(text):
    """Home Assistant's live context (YAML-like text, maybe JSON-wrapped) -> [{names, domain, state, attrs}]."""
    try:
        text = json.loads(text).get("result", text)
    except (ValueError, AttributeError):
        pass
    devices = []
    for block in re.split(r"\n- (?=names:)", "\n" + text)[1:]:
        d = {"names": [], "domain": "", "state": "", "attrs": {}}
        for line in block.splitlines():
            key, _, value = line.strip().partition(":")
            value = value.strip().strip("'\"")
            if key == "names":
                d["names"] = [n.strip() for n in value.split(",") if n.strip()]
            elif key in ("domain", "state"):
                d[key] = value
            elif line.startswith("    ") and value:
                d["attrs"][key] = value
        if d["names"]:
            devices.append(d)
    return devices


def describe(d):
    """One spoken-friendly line per device."""
    name, state, a = d["names"][0], d["state"], d["attrs"]
    if d["domain"] == "binary_sensor" and a.get("device_class") == "motion":
        state = "motion detected" if state == "on" else "no motion"
    elif d["domain"] == "binary_sensor" and a.get("device_class") in ("door", "window", "opening", "garage_door"):
        state = "open" if state == "on" else "closed"
    elif a.get("unit_of_measurement"):
        state = f"{state} {a['unit_of_measurement']}"
    also = f" (also called {', '.join(d['names'][1:])})" if len(d["names"]) > 1 else ""
    return f"- {name}{also}: {state}"


def confirmed(raw, name):
    """Home Assistant's reply to a switch: true only if it reports that device done and nothing failed."""
    try:
        r = json.loads(raw)
        data = r.get("data", {})
        return (r.get("response_type") == "action_done" and not data.get("failed")
                and any(x.get("name", "").lower() == name.lower() for x in data.get("success", [])))
    except (ValueError, AttributeError):
        return False


LIGHT_RE = re.compile(r"\b(light|lights|lighting|lamps?)\b", re.I)
GENERIC = {"light", "lamp", "switch", "sensor", "motion", "temperature", "humidity", "record", "door", "fan", "outlet"}


def find(devices, text):
    """The device a phrase names. A name's own words ("kitchen", "landscape") must be said: a shared word like
    "lights" alone never picks a device. Brand and model words in long names don't have to be said."""
    said = words(text)
    best, score = None, 0.0
    for d in devices:
        for n in d["names"]:
            own = words(n) - GENERIC
            if not own or not own & said:
                continue
            hit = len(own & said) / min(len(own), 2) + 0.1 * len((words(n) & GENERIC) & said)
            if hit > score:
                best, score = d, hit
    return best if score >= 0.5 else None


class Home(Skill):
    name = "home"
    priority = 25  # after timers, reminders and memory ("remember to turn off the lights" is a note); before the model
    VERIFY_S, POLL_S = 3.0, 0.5  # after HA says "done", watch the real state this long before saying it failed
    RETRY_S = 60.0  # after Home Assistant failed to answer, don't try again for this long (no 8 s wait per question)

    def __init__(self, ctx):
        super().__init__(ctx)
        self.client, self.failed = None, False
        self.down_until = 0.0
        self.pending = {}  # device -> the switch its background check is watching (a newer switch cancels it)
        self.names = set()  # words in device names, from the last successful read (no HA call per question)
        self.writable = {w.lower() for w in ctx.settings.ha_writable}
        self.last = {}  # conversation id -> (device switched, how many requests the conversation had then)

    def enabled(self):
        return bool(self.ctx.settings.ha_url)

    def _token(self):
        try:
            with open(self.ctx.settings.ha_token_file) as f:
                return f.read().strip()
        except OSError:
            return ""

    def _call(self, name, args):
        if time.time() < self.down_until:
            raise ConnectionError("not answering; trying again shortly")
        if self.client is None:
            self.client = MCPClient(self.ctx.settings.ha_url, timeout=8, token=self._token())
        try:
            return self.client.call(name, args)
        except ToolError:
            raise  # Home Assistant answered: it is up
        except Exception:
            self.down_until = time.time() + self.RETRY_S
            raise

    def start(self):
        if not self._token():
            self.ctx.log(f"[home: no token in {self.ctx.settings.ha_token_file}; Home Assistant off]")
            self.failed = True
            return
        try:
            n = len(self.devices())
            self.ctx.log(f"[home: Home Assistant ready, {n} devices; can switch: "
                         f"{', '.join(self.ctx.settings.ha_writable) or 'nothing'}]")
        except Exception as e:
            self.ctx.log(f"[home: Home Assistant unavailable ({e}); will retry when asked]")

    def devices(self):
        devices = parse_context(self._call("homeassistant__GetLiveContext", {}))
        self.names = {w for d in devices for n in d["names"] for w in words(n)} - {"home", "temp"}
        return devices

    def prompt(self):
        if self.failed:
            return ""
        can = ", ".join(self.ctx.settings.ha_writable) or "nothing"
        return ("Smart home: when the user asks about the home you are given the live state of its devices; answer "
                "from it (it is current, prefer it over the internet for temperatures and humidity). Switching is done "
                f"by a separate command, never by you, and only on or off (no dimming or brightness) for: {can}. "
                "Never say you switched something. If asked to switch anything not in that list, say you can only "
                "read it. But a request that sounds like switching one of those devices and that the command did not "
                "act on (words missing, misheard, or \"them\" with no device) was not heard properly, not refused: "
                "never say you can't control it; say you didn't catch that and ask for the full command, like "
                f"\"turn off the {(self.ctx.settings.ha_writable or ['kitchen lights'])[0]}\". Don't ask yes or no. Never offer "
                "to switch something or ask whether they want it switched: a \"yes\" can't do it, only their own full "
                "command does (2026-12-08: \"Would you like me to turn them on?\", then \"yes\" got \"I can only read them\").")

    # ----- switching -----
    def commands(self, turn):
        if self.failed:
            return None
        text = turn.text
        wants_on, wants_off = bool(ON_RE.search(text)), bool(OFF_RE.search(text))
        if not (wants_on or wants_off):
            return None
        if QUESTION_RE.search(text) and not ASKS_TO_ACT.search(text):
            return None  # "is the kitchen light on?" is a question, not a command
        if NEGATED.search(text) or explicit_request(text):
            return None  # "don't turn off ...", "remember to turn off ...": not a command to switch now
        follow = self._follow_up(turn)
        if not (self.names & words(text) or LIGHT_RE.search(text) or follow):
            return None  # "put on some music", "kill a process": no device named, so don't ask Home Assistant
        try:
            devices = self.devices()
        except Exception as e:
            return f"I can't reach Home Assistant right now. ({str(e)[:60]})"
        answers, done = [], set()
        for part in re.split(r"\s*(?:,|\band\b|\bthen\b)\s*", text):
            on, off = bool(ON_RE.search(part)), bool(OFF_RE.search(part))
            if on == off:
                on, off = wants_on and not wants_off, wants_off and not wants_on
                if on == off:
                    continue
            d = find(devices, part) or self._only_writable(devices, part)
            if d is None and follow and PRONOUN_RE.search(part):
                d = next((x for x in devices if x["names"][0] == follow), None)
            if d is None or d["names"][0] in done:
                continue
            done.add(d["names"][0])
            answers.append(self._switch(d, on, turn.source))
            self.last[turn.conversation.id] = (d["names"][0], len(turn.conversation.user_texts()))
        if not answers:
            return None  # no device named: let the model answer (it can't switch anything)
        turn.tools_used.append("home")
        return " ".join(answers)

    def _follow_up(self, turn):
        """The device 'it'/'them' means: the one switched by the request just before this one, in this
        conversation. Anything older is too ambiguous; then the model answers and check() keeps it honest."""
        if not PRONOUN_RE.search(turn.text):
            return None
        name, at = self.last.get(turn.conversation.id, (None, -1))
        return name if at == len(turn.conversation.user_texts()) - 1 else None

    def check(self, turn, sentence):
        """A sentence from the model saying something was switched, when the code switched nothing: replaced."""
        if self.failed or "home" in turn.tools_used:
            return None
        if MUSIC_RE.search(sentence):  # "I've turned up the volume": the radio skill checks music claims (trap 2026-11-30)
            return None
        asked = (ON_RE.search(turn.text) or OFF_RE.search(turn.text)) and not QUESTION_RE.search(turn.text)
        if not (CLAIM_RE.search(sentence) or (asked and STATE_CLAIM_RE.search(sentence))):
            return None
        example = self.ctx.settings.ha_writable[0] if self.ctx.settings.ha_writable else "kitchen lights"
        return f"Sorry, I didn't switch anything. Name the device, like: turn on the {example}."

    def _only_writable(self, devices, part):
        """'turn the light on' with no room: fine when exactly one switchable light exists. Not when another word
        names something ('turn on the bedroom lamp' must not switch the kitchen lights)."""
        if not re.search(r"\b(light|lights|lamp)\b", part, re.I) or words(part) - PLAIN_WORDS:
            return None
        mine = [d for d in devices if any(n.lower() in self.writable for n in d["names"])
                and any(re.search(r"\b(light|lights|lamp)\b", n, re.I) for n in d["names"])]
        return mine[0] if len(mine) == 1 else None

    def _switch(self, d, on, source=""):
        name = d["names"][0]
        if not any(n.lower() in self.writable for n in d["names"]):
            return f"I can read the {name}, but I'm not allowed to switch it."
        word = "on" if on else "off"
        if d["state"] == word:
            return f"The {name} {'are' if name.lower().endswith('s') else 'is'} already {word}."
        started = time.time()
        try:
            raw = self._call("intent__HassTurnOn" if on else "intent__HassTurnOff", {"name": name})
            ok = confirmed(raw, name)
        except Exception:
            ok = False
        self.ctx.log(f"[home: turn {word} {name}: {'done' if ok else 'FAILED'}] ({time.time() - started:.2f}s)")
        if not ok:
            return f"Home Assistant didn't confirm turning {word} the {name}."
        check = object()
        self.pending[name] = check
        threading.Thread(target=self._verify, args=(name, word, source, check), daemon=True).start()
        return f"{name} {'are' if name.lower().endswith('s') else 'is'} {word}."

    def _verify(self, name, word, source, check=None):
        """Home Assistant's "done" means it sent the command; a switch that is offline or missed it never changes.
        Watch the real state for a few seconds and speak up only if it didn't change."""
        deadline, state = time.time() + self.VERIFY_S, "?"
        while time.time() < deadline:
            time.sleep(self.POLL_S)
            if self.pending.get(name) is not check:
                return  # switched again since: that switch has its own check
            try:
                state = next((d["state"] for d in self.devices() if d["names"][0] == name), "missing")
            except Exception:
                state = "unreachable"
            if state == word:
                self.ctx.log(f"[home: {name} verified {word}]")
                return
        if self.pending.get(name) is not check:
            return
        self.ctx.log(f"[home: {name} still {state} after {self.VERIFY_S:.0f}s]")
        why = {"unavailable": "it shows as unavailable", "unreachable": "I lost Home Assistant"}.get(
            state, f"it still shows {state}")
        self.ctx.notify(Notice(f"The {name} didn't actually turn {word}; {why}. The switch may be offline.",
                               source=source))

    # ----- reading -----
    def before_llm(self, turn):
        if self.failed or "home" in turn.tools_used or not self._about_home(turn.text):
            return
        started = time.time()
        try:
            text = "Live state of the home (just read from Home Assistant):\n" + "\n".join(
                describe(d) for d in self.devices())
        except Exception as e:  # not "home_state": the weather skill still answers "temperature outside?"
            self.ctx.log(f"[home: read FAILED ({e})] ({time.time() - started:.2f}s)")
            turn.add_tool_result("home_unavailable", {}, f"Home Assistant could not be reached: {e}")
            return
        self.ctx.log(f"[home: read state] ({time.time() - started:.2f}s)")
        turn.add_tool_result("home_state", {}, text)

    def _about_home(self, text):
        if FORECAST_RE.search(text) and not re.search(r"\bsensors?\b", text, re.I):
            return False  # weather and forecasts come from the weather skill
        place = PLACE_RE.search(text)
        city = self.ctx.settings.home_city.split(",")[0].strip().lower()
        if place and re.search(r"\btemperature\b", text, re.I) and not (city and place.group(1).lower().startswith(city)):
            return False  # "temperature in Chicago": somewhere else, so the weather skill answers
        return bool(HOME_WORDS.search(text) or self.names & words(text))


SKILL = Home
