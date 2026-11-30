"""Internet radio by voice, handled in code: the model never starts music or decides what plays.

    "play 80s music" / "put on some Christmas music" / "play jazz radio" / "play 80s rock"
    "something else" / "next station"      "stop the music" (or just "stop" while music plays)
    "what's playing?"                      "turn it up" / "quieter"

Stations come from Radio Browser (radio-browser.info): a free, open directory of public internet radio streams,
no key or account. Only the search words leave the Mac. Playback is the front end's job (ctx.player(source)): the
headset front end plays on the Mac speaker; a front end without a player says so. A station that won't start is
skipped for the next one (measured 2026-11-30: 1 of the top 5 "80s" stations was dead).
"""
import json
import re
import urllib.parse
import urllib.request

from ..base import Said, Skill, Tool

HOSTS = ("de1.api.radio-browser.info", "de2.api.radio-browser.info", "fi1.api.radio-browser.info")
AGENT = "VoiceLoop/0.1"
TRIES = 5  # stations tried before giving up

DECADES = {"fifties": "50s", "sixties": "60s", "seventies": "70s", "eighties": "80s", "nineties": "90s"}
SYNONYMS = {"xmas": "christmas",  # moods -> a genre the directory knows (trap R10: "upbeat" found nothing)
            "upbeat": "pop", "happy": "pop", "energetic": "dance", "party": "dance", "relaxing": "chillout",
            "relaxed": "chillout", "chill": "chillout", "calm": "ambient", "mellow": "chillout"}
FILLER = {"music", "songs", "song", "radio", "station", "stations", "some", "the", "a", "an", "from", "me", "for",
          "please", "on", "tunes", "any", "of", "something", "anything", "by", "kind", "good", "nice",
          "more", "bit", "little"}
DECADE_RE = re.compile(r"\b(?:19)?'?([5-9]0)'?s\b")

NEXT = re.compile(r"(play )?(something else|(a )?(different|another|other) (station|one|song|channel|music)|"
                  r"next( station| song| channel)?|skip( this| it| this station| this song)?|"
                  r"change (the )?(station|channel))")
WHAT = re.compile(r"what('s| is) (playing|this|on)|what station is (this|playing|it|that)|what am i listening to|"
                  r"what('s| is) this (station|song)|(is|are) (there )?(any |the )?(music|radio|anything|something) "
                  r"(playing|on)( right now| now)?")
# Volume: found anywhere in the sentence ("turn the music louder", "can you turn it up a bit"), since it only acts
# while music plays; live 2026-11-30 "Turn the music louder." missed an exact-phrase list and went to the model.
THING = r"(it|that|this|the (music|radio|volume|sound))"
LOUDER = re.compile(rf"\b(louder|turn {THING} up|turn up( {THING})?|(volume|sound) up|crank it|more volume|too quiet|"
                    r"can'?t hear (it|the music))\b")
QUIETER = re.compile(rf"\b(quieter|softer|turn {THING} down|turn down( {THING})?|(volume|sound) down|less volume|"
                     rf"lower {THING}|too loud)\b")
OTHER_THING = re.compile(r"\b(lights?|lamps?|heat|heater|thermostat|fan|tv|temperature|ac)\b")  # not the music
STOP = re.compile(r"(stop|pause|turn off|switch off|end|kill) (the |this )?(music|radio|station|stream|song)|"
                  r"(turn|switch) (the |this )?(music|radio) off")
BARE_STOP = re.compile(r"(stop|pause|stop it|that's enough|enough)")
PLAY = re.compile(r"(?:can you |could you |would you )?(?:please )?(?:play|put on)\b(.*)")
NOT_RADIO = re.compile(r"\b(game|games|joke|jokes|trivia|video|movie|along)\b")

# Live 2026-11-30: "play greatful dead" (no station found) -> the model, no tool called: "Playing Australian Digital
# Radio Network - Grateful Dead (MP3)." (an invented station). Any "playing" with nothing started is a claim.
CLAIM = re.compile(r"\b(playing|i('ve| have) (just )?(put on|started|turned on|queued)|here('s| is) some|"
                   r"tuning in|tuned in|starting)\b", re.I)
ACTION_CLAIM = re.compile(r"\b(playing|stopping|stopped|skipping|switching|changing|changed|lowering|lowered|"
                          r"raising|raised|quieting|quieter|louder|turning (it |the \w+ )?(up|down)|turned (it |the \w+ )?"
                          r"(up|down)|volume|next (song|station|track))\b", re.I)
DENIAL = re.compile(r"\b(no|not|nothing|isn'?t|aren'?t|can'?t|cannot|don'?t|didn'?t|won'?t)\b", re.I)
ASKED_MUSIC = re.compile(r"\b(play|music|songs?|radio|station|tunes|put .{0,30}\bon)\b", re.I)


def _clean(text):
    return re.sub(r"\s+", " ", re.sub(r"[.!?,]+$", "", text.lower().strip())).strip()


def query_terms(query):
    return query.split()


def normalize(words):
    text = DECADE_RE.sub(lambda m: m.group(1) + "s", " ".join(words))
    out = []
    for w in text.split():
        w = SYNONYMS.get(DECADES.get(w, w), DECADES.get(w, w))
        if w not in FILLER:
            out.append(w)
    return " ".join(out)


def parse(text):
    """('play', query) | ('stop', None | 'bare') | ('next'|'what'|'louder'|'quieter', None) | None."""
    t = _clean(text)
    t = re.sub(r"^(hey )?jarvis,? ", "", t)
    for rx, name in ((STOP, "stop"), (NEXT, "next"), (WHAT, "what")):
        if rx.fullmatch(re.sub(r",? please$", "", t)):
            return name, None
    if not OTHER_THING.search(t):
        for rx, name in ((QUIETER, "quieter"), (LOUDER, "louder")):  # quieter first: "too loud" isn't "louder"
            if rx.search(t):
                return name, None
    if BARE_STOP.fullmatch(t):
        return "stop", "bare"
    m = PLAY.fullmatch(t)
    if not m or NOT_RADIO.search(m.group(1)):
        return None
    return "play", normalize(m.group(1).split())


def sentence(text):
    """End with a period unless the station name already ends a sentence ("Christmas FM Non-stop!." was said)."""
    return text if text[-1:] in ".!?" else text + "."


def display(name):
    """A station name fit to say: no symbols at the ends, no tag lists ("0R - 80s ROCK || Classic Rock, Hard Rock,
    ..." was a real name), and SHOUTED words (5+ letters) in normal case; short ones like NPR stay."""
    name = re.split(r"\s*\|+\s*", name.strip())[0]
    if len(name) > 40:
        name = name.split(",")[0]
    name = re.sub(r"\b[A-Z]{5,}\b", lambda m: m.group(0).capitalize(), name)
    return re.sub(r"\s+", " ", re.sub(r"^[^\w]+|[^\w!?)]+$", "", name)).strip()[:60] or "this station"


def rank(stations, terms):
    """Stations naming every search word first, and among those, names without another decade ("80s" should not
    start on a "70s 80s 90s" mix); then the most played. Duplicate stream addresses are dropped."""
    def tier(s):
        name = s["name"].lower()
        if not all(t in name for t in terms):
            return 2
        others = {d + "s" for d in ("50", "60", "70", "80", "90")} - set(terms)
        return 1 if any(re.search(rf"\b{o}\b", name) for o in others) else 0
    seen, out = set(), []
    for s in sorted(stations, key=lambda s: (tier(s), -int(s.get("clickcount") or 0))):
        if s["url"] not in seen:
            seen.add(s["url"])
            out.append(s)
    return out


class Directory:
    """Radio Browser search (read-only). Returns [{name, url, tags, clickcount}]."""

    def _get(self, path, params):
        last = None
        for host in HOSTS:
            url = f"https://{host}{path}?" + urllib.parse.urlencode(params)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": AGENT})
                with urllib.request.urlopen(req, timeout=6) as r:
                    return json.load(r)
            except Exception as e:  # try the next mirror
                last = e
        raise ConnectionError(f"radio directory unreachable: {last}")

    def search(self, terms):
        base = {"hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": "40"}
        rows = self._get("/json/stations/search", {**base, "tagList": ",".join(terms)})
        if not rows:  # no station has all the tags: try the words as a name ("play NPR", "play Heart 80s")
            rows = self._get("/json/stations/search", {**base, "name": " ".join(terms)})
        return [{"name": r.get("name", ""), "url": r.get("url_resolved") or r.get("url", ""),
                 "tags": r.get("tags", ""), "clickcount": r.get("clickcount", 0)} for r in rows if r.get("url")]


NOT_FOUND = "I couldn't find a"


class PlayError(RuntimeError):
    pass


class Radio(Skill):
    name = "radio"
    priority = 15  # after timers and reminders ("remind me to play ..."), before memory and home ("turn off the radio")

    def __init__(self, ctx):
        super().__init__(ctx)
        self.directory = Directory()
        self.results = {}  # source -> (query, ranked stations, index of the one playing)

    def player(self, source):
        get = getattr(self.ctx, "player", None)
        return get(source) if get else None

    def commands(self, turn):
        """Clear phrasings, at once and in code. Anything else (and a kind no station matches, e.g. "something
        upbeat") goes to the model, which has the radio tools and knows what is playing."""
        intent = parse(turn.text)
        if intent is None:
            return None
        kind, arg = intent
        if kind == "play" and arg:
            p = self.player(turn.source)
            if p is None:
                return "I can't play music on this device yet."
            reply = self.play(turn.source, p, arg)
            return None if reply.startswith(NOT_FOUND) else reply
        return self.control(turn.source, kind, arg)

    def control(self, source, kind, arg=None):
        p = self.player(source)
        playing = p is not None and p.playing
        if kind == "play":
            return self.play(source, p, arg)
        if kind == "what":
            return sentence(f"This is {display(p.now)}") if playing else "Nothing's playing right now."
        if not playing:  # "something else", "turn it up", a bare "stop": not about music when nothing plays
            return "Nothing's playing right now." if (kind == "stop" and arg is None) else None
        if kind == "stop":
            p.stop()
            return "Okay, music off."
        if kind in ("louder", "quieter"):
            before = p.level
            after = p.volume(0.15 if kind == "louder" else -0.15)
            if after == before:
                return ("That's as loud as I can play it; turn up the speaker for more." if kind == "louder"
                        else "That's as quiet as it goes.")
            return "Louder." if kind == "louder" else "Quieter."
        query, stations, i = self.results.get(source, ("", [], -1))
        return self._start(source, p, query, stations, i + 1, f"That was the last {query} station I found.")

    def play(self, source, p, query):
        if not query:
            return "What kind? For example: play 80s music, or play jazz."
        if p is None:
            return "I can't play music on this device yet."
        try:
            stations = rank(self.directory.search(query_terms(query)), query_terms(query))
        except Exception as e:
            self.ctx.log(f"[radio: {e}]")
            return "I can't reach the radio directory right now."
        if not stations:
            return f"{NOT_FOUND} {query} station."
        return self._start(source, p, query, stations, 0,
                           f"I found {query[:1].upper() + query[1:]} stations, but none of them would play right now.")

    def _start(self, source, p, query, stations, start, none_left):
        for i in range(start, min(len(stations), start + TRIES)):
            s = stations[i]
            try:
                p.play(s["url"], display(s["name"]))
            except Exception as e:
                self.ctx.log(f"[radio: {display(s['name'])} would not play: {str(e)[:80]}]")
                continue
            self.results[source] = (query, stations, i)
            self.ctx.log(f"[radio: playing {display(s['name'])} ({s['url']})]")
            return sentence(f"Playing {display(s['name'])}")
        return none_left  # "something else" with none left: the current station keeps playing

    # ----- the model's side -----
    def before_llm(self, turn):
        self.source = turn.source  # the tools act on the front end that asked

    def tools(self):
        """Live 2026-11-30: "Turn it out." (misheard "turn it up") and "up." reached a model with no radio controls
        and no idea music was playing. With these it works the radio for whatever the code's phrases don't catch."""
        if self.player(getattr(self, "source", "")) is None:
            return []
        return [Tool("radio_play", "Start internet radio. Use when the user wants music of some kind.",
                     {"type": "object", "required": ["kind"], "properties": {"kind": {
                         "type": "string", "description": "One common genre, decade or station word the radio "
                         "directory knows, e.g. pop, dance, rock, jazz, classical, country, christmas, 80s, npr. Turn "
                         "moods into a genre: upbeat -> pop or dance, relaxing -> chillout or ambient."}}},
                     self._tool_play, filler=False),
                Tool("radio_control", "Control the music that is playing: louder, quieter, a different station, "
                     "stop it, or what is playing.",
                     {"type": "object", "required": ["action"], "properties": {"action": {
                         "type": "string", "enum": ["louder", "quieter", "next", "stop", "what"]}}},
                     self._tool_control, filler=False)]

    def _tool_play(self, kind=""):
        query = normalize(str(kind).lower().split())
        reply = self.control(self.source, "play", query)
        if reply.startswith(NOT_FOUND):
            return (f"{reply} Nothing is playing from this request. You may try once more with another word for the "
                    "same thing (a corrected spelling, the genre of the same name). Never play a different kind of "
                    "music than they asked for without asking first (trap R4: asked for Queen, it played pop); "
                    "otherwise tell the user you couldn't find one.")
        return Said(reply)  # what played (or why not) is said by this code, not re-worded by the model

    def _tool_control(self, action=""):
        reply = self.control(self.source, action)
        return Said(reply) if reply else "Nothing is playing, so there was nothing to change."

    def prompt(self):
        """What's playing, so the model doesn't say "say play some music" over the music (live 2026-11-30)."""
        now = [p.now for p in (self.player(src) for src in self.results) if p is not None and p.playing]
        if not now:
            return ""
        return (f"Music is playing right now: {display(now[0])}. For any request about it (even misheard ones like "
                "\"turn it out\" or a lone \"up\"), call radio_control or radio_play first. Saying you changed the "
                "music without calling the tool changes nothing and is a false statement. While music plays, a short "
                "or garbled request (speech recognition mishears over music) is almost always about the music: pick "
                "the closest radio_control action. If you really can't tell what they want, ask.")

    def check(self, turn, sentence):
        """The model saying it did something to the music when no radio tool ran this turn. Trap 2026-11-30: with
        tools offered it still answered "Quieting the music." / "Playing the next song." and called nothing."""
        p = self.player(turn.source)
        if any(t.startswith("radio_") for t in turn.tools_used):
            # Once a radio tool acted, its own report is the reply (base.Said); matching the model's wording to
            # the station name misfired live ("Grateful Dead Radio" vs "Grateful Dead Radio - WGDR").
            return None
        if p is not None and p.playing:
            if ACTION_CLAIM.search(sentence) and not DENIAL.search(sentence):
                return ("I didn't change the music. Say turn it up, quieter, something else, or stop the music.")
            return None
        if ASKED_MUSIC.search(turn.text) and CLAIM.search(sentence) and not DENIAL.search(sentence):
            return "I didn't start any music. Say play and a kind of music, like: play 80s music."
        return None


SKILL = Radio
