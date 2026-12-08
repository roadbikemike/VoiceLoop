"""Radio skill: internet radio by voice, handled in code (the model never starts or claims music).
Pre-registered 2026-11-30, before the skill was written. Fake station directory and player: no network, no audio."""
import pytest

from voiceloop.skills import radio
from voiceloop.skills.radio import Radio, parse, query_terms

STATIONS = {
    "80s": [
        {"name": "  # Classic Rock 70s 80s 90s Mix ", "url": "http://x/rock", "tags": "rock,80s,90s", "clickcount": 900},
        {"name": "Heart 80s", "url": "http://x/heart80s", "tags": "80s,pop", "clickcount": 500},
        {"name": "80s Drive", "url": "http://x/drive", "tags": "80s", "clickcount": 170},
    ],
    "80s,rock": [{"name": "80s Rock Hits", "url": "http://x/80srock", "tags": "80s,rock", "clickcount": 50}],
    "christmas": [{"name": "Christmas FM Non-stop!", "url": "http://x/xmas", "tags": "christmas", "clickcount": 2500},
                  {"name": "Smooth Christmas", "url": "http://x/smooth", "tags": "christmas", "clickcount": 70}],
    "jazz": [{"name": "Jazz24", "url": "http://x/jazz24", "tags": "jazz", "clickcount": 400}],
    "grateful,dead": [{"name": "Grateful Dead Radio", "url": "http://x/gd", "tags": "", "clickcount": 500}],
}


class FakeDirectory:
    def __init__(self):
        self.down = False

    def suggest(self, query):
        return {"greatful dead": "grateful dead", "jaz": "jazz"}.get(query)

    def search(self, terms):
        if self.down:
            raise ConnectionError("no route to host")
        return [dict(s) for s in STATIONS.get(",".join(terms), [])]


class FakePlayer:
    def __init__(self, dead=()):
        self.dead, self.tried, self.now, self.level = set(dead), [], None, 0.5

    @property
    def playing(self):
        return self.now is not None

    def play(self, url, name):
        self.tried.append(url)
        if url in self.dead:
            raise radio.PlayError("no audio")
        self.now = name

    def stop(self):
        self.now = None

    def volume(self, delta):
        self.level = min(1.0, max(0.05, self.level + delta))
        return self.level


class T:  # the bits of a Turn the skill uses
    def __init__(self, text, source="headset"):
        self.text, self.source, self.tools_used = text, source, []


@pytest.fixture
def setup(ctx):
    player = FakePlayer()
    ctx.player = lambda source: player if source == "headset" else None
    r = Radio(ctx)
    r.directory = FakeDirectory()
    return r, player


@pytest.mark.parametrize("text, expect", [
    ("Play 80s music.", ("play", "80s")),
    ("play some 80's music", ("play", "80s")),
    ("Play eighties music please", ("play", "80s")),
    ("play music from the 1980s", ("play", "80s")),
    ("Play xmas music", ("play", "christmas")),
    ("Put on some Christmas music.", ("play", "christmas")),
    ("play 80s rock", ("play", "80s rock")),
    ("Play jazz radio", ("play", "jazz")),
    ("play some music", ("play", "")),
    ("Stop the music.", ("stop", None)),
    ("turn off the radio", ("stop", None)),
    ("pause the music", ("stop", None)),
    ("something else", ("next", None)),
    ("Play a different station", ("next", None)),
    ("What's playing?", ("what", None)),
    ("what station is this", ("what", None)),
    ("Is any music playing?", ("what", None)),
    ("is the radio on", ("what", None)),
    ("turn it up", ("louder", None)),
    ("Turn the music louder.", ("louder", None)),          # live 2026-11-30: went to the model
    ("can you turn it up a bit", ("louder", None)),
    ("turn up the volume please", ("louder", None)),
    ("it's too quiet", ("louder", None)),
    ("that's too loud", ("quieter", None)),
    ("turn it down a little", ("quieter", None)),
    ("turn the kitchen lights up", None),                  # not the music
    ("turn down the heat", None),
    ("Quieter.", ("quieter", None)),
    ("Can you put on something relaxing?", ("play", "chillout")),     # moods map to a genre (trap R10)
    ("Play something more upbeat.", ("play", "pop")),
    ("could you play me something by Queen", ("play", "queen")),
    ("play something good", ("play", "")),
    ("play a game with me", None),
    ("remember to play jazz on Friday", None),
    ("what's the weather", None),
])
def test_parse(text, expect):
    assert parse(text) == expect


def test_query_terms():
    assert query_terms("80s rock") == ["80s", "rock"]


def test_play_ranks_names_first(setup):
    r, player = setup
    assert r.commands(T("Play 80s music.")) == "Playing Heart 80s."  # "80s" in the name beats a bigger mixed station
    assert player.now == "Heart 80s"


def test_two_tags(setup):
    r, player = setup
    assert r.commands(T("play 80s rock")) == "Playing 80s Rock Hits."


def test_dead_station_falls_through(setup):
    r, player = setup
    player.dead = {"http://x/xmas"}
    assert r.commands(T("play christmas music")) == "Playing Smooth Christmas."
    assert player.tried == ["http://x/xmas", "http://x/smooth"]


def test_all_dead_is_said_plainly(setup):
    r, player = setup
    player.dead = {"http://x/xmas", "http://x/smooth"}
    assert r.commands(T("play christmas music")) == "I found Christmas stations, but none of them would play right now."
    assert not player.playing


def test_nothing_found_goes_to_the_model_which_hears_it_plainly(setup):
    """Changed 2026-11-30 (founder's go on radio tools): a kind no station matches goes to the model, which may try
    another genre word ("upbeat" -> pop); the tool tells it plainly that nothing was found. Trap R2/R4 keep the rule
    that nothing plays and nothing is claimed."""
    r, player = setup
    assert r.commands(T("play polka dubstep music")) is None
    r.source = "headset"
    assert r._tool_play("polka dubstep").startswith("I couldn't find a polka dubstep station. Nothing is playing")
    assert player.tried == [] and not player.playing


def test_tools(setup):
    r, player = setup
    r.source = "speaker-1"
    assert r.tools() == []  # no player on this device: no radio tools
    r.source = "headset"
    assert [t.name for t in r.tools()] == ["radio_play", "radio_control"]
    assert r._tool_play("Jazz") == "Playing Jazz24."
    assert r._tool_control("louder") == "" and player.level == pytest.approx(0.65)
    assert r._tool_control("what") == "This is Jazz24."
    assert r._tool_control("stop") == "" and not player.playing  # silent: no words
    assert r._tool_control("louder") == "Nothing is playing, so there was nothing to change."


def test_claim_after_the_tool_played_is_fine(setup):
    r, player = setup
    t = T("put on something upbeat")
    t.tools_used = ["radio_play"]
    player.now = "Dance FM"  # the tool really started it (the check now compares with what plays)
    assert r.check(t, "Now playing Dance FM.") is None


def test_directory_down(setup):
    r, player = setup
    r.directory.down = True
    assert r.commands(T("play jazz")) == "I can't reach the radio directory right now."


def test_no_kind_asks(setup):
    r, player = setup
    assert r.commands(T("play some music")) == "What kind? For example: play 80s music, or play jazz."


def test_no_player_here(setup):
    r, player = setup
    assert r.commands(T("play jazz", source="speaker-1")) == "I can't play music on this device yet."


def test_next_stop_what(setup):
    r, player = setup
    r.commands(T("play 80s music"))
    assert r.commands(T("What's playing?")) == "This is Heart 80s."
    assert r.commands(T("something else")) == "Playing 80s Drive."  # next in the same search, not the one playing
    assert r.commands(T("turn it up")) == ""
    assert r.commands(T("Stop the music.")) == ""  # stopping is silent
    assert not player.playing


def test_only_when_playing(setup):
    r, player = setup
    for text in ("something else", "turn it up", "quieter", "stop"):
        assert r.commands(T(text)) is None  # not about music when nothing plays: other skills or the model answer
    assert r.commands(T("What's playing?")) == "Nothing's playing right now."
    assert r.commands(T("stop the music")) == "Nothing's playing right now."


def test_bare_stop_stops_music(setup):
    r, player = setup
    r.commands(T("play jazz"))
    assert r.commands(T("Stop.")) == "" and not player.playing


def test_station_names_cleaned(setup):
    r, player = setup
    player.dead = {"http://x/heart80s", "http://x/drive"}
    assert r.commands(T("play 80s music")) == "Playing Classic Rock 70s 80s 90s Mix."


@pytest.mark.parametrize("sentence", ["Now playing some smooth jazz for you.", "I've put on some relaxing music.",
                                      "I'm playing Christmas songs now."])
def test_model_music_claim_is_replaced(setup, sentence):
    r, _ = setup
    assert r.check(T("could you put something relaxing on?"), sentence).startswith("I didn't start any music.")


def test_model_talking_about_music_is_fine(setup):
    r, _ = setup
    assert r.check(T("who sang take on me?"), "A-ha sang Take On Me in 1985.") is None
    # trap run 2026-11-30: a true denial was replaced
    assert r.check(T("is any music playing on the radio?"), "No music is playing right now.") is None


@pytest.mark.parametrize("name, said", [
    ("0R - 80s ROCK || Classic Rock, Hard Rock, Pop Rock, Rock Hits, Guitar, Ballads", "0R - 80s ROCK"),
    ("101 SMOOTH JAZZ", "101 Smooth JAZZ"),
    ("WUNC 91.5 NPR Newscast", "WUNC 91.5 NPR Newscast"),
    ("Christmas FM Non-stop!", "Christmas FM Non-stop!"),
    ("SomaFM Underground 80s (128k MP3)", "SomaFM Underground 80s"),     # live 2026-11-30: bitrates were said
    ("SomaFM Christmas Lounge 256k", "SomaFM Christmas Lounge"),
    ("Grateful Dead (MP3)", "Grateful Dead"),
    ("Radio Paradise Rock Mix AAC", "Radio Paradise Rock Mix"),
    ("Jazz24 [AAC/64 kbit]", "Jazz24"),
    ("  # Classic Rock 70s 80s 90s Mix ", "Classic Rock 70s 80s 90s Mix"),
])
def test_display_names(name, said):  # real names from the directory, 2026-11-30
    assert radio.display(name) == said


def test_no_double_punctuation(setup):  # live 2026-11-30: "Playing Christmas FM Non-stop!."
    r, player = setup
    assert r.commands(T("play christmas music")) == "Playing Christmas FM Non-stop!"
    assert r.commands(T("what's playing")) == "This is Christmas FM Non-stop!"


def test_volume_limits(setup):
    r, player = setup
    r.commands(T("play jazz"))
    player.level = 1.0
    assert r.commands(T("louder")) == "That's as loud as I can play it; turn up the speaker for more."
    player.level = 0.05
    assert r.commands(T("quieter")) == "That's as quiet as it goes."


def test_prompt_says_what_plays(setup):  # live: the model said "say play some music" while music played
    r, player = setup
    assert r.prompt() == ""
    r.commands(T("play jazz"))
    assert "Music is playing right now: Jazz24." in r.prompt()
    r.commands(T("stop the music"))
    assert r.prompt() == ""


@pytest.mark.parametrize("sentence", ["Quieting the music.", "Playing the next song.", "lowering the volume", "loudening the music.", "radio_control(action='stop')",
                                      "I've turned up the volume on Heart 80s.", "Stopping Heart 80s."])
def test_music_action_without_tool_is_replaced(setup, sentence):  # trap 2026-11-30, tools offered, none called
    r, player = setup
    r.commands(T("play jazz"))
    assert r.check(T("up"), sentence) == "I didn't change the music. Say turn it up, quieter, something else, or stop the music."


def test_music_playing_unrelated_answer_is_fine(setup):
    r, player = setup
    r.commands(T("play jazz"))
    assert r.check(T("what's the temperature inside?"), "It's 45 degrees inside.") is None


def test_tool_results_are_said_as_is(setup):  # live 2026-11-30: a name-matching check replaced a true reply
    from voiceloop.base import Said
    r, player = setup
    r.source = "headset"
    assert isinstance(r._tool_play("jazz"), Said)
    assert isinstance(r._tool_control("louder"), Said)
    assert not isinstance(r._tool_play("polka dubstep"), Said)  # not found: the model may try another word
    r._tool_control("stop")
    assert not isinstance(r._tool_control("louder"), Said)


def test_bare_playing_claim_is_caught(setup):  # live 2026-11-30, nothing was playing
    r, player = setup
    t = T("play greatful dead")
    assert r.check(t, "Playing Australian Digital Radio Network - Grateful Dead (MP3).") is not None
    assert r.check(t, "Nothing is playing right now.") is None



def test_curated_and_better_streams_first():  # founder 2026-11-30: rank by rating and sound, not recent clicks
    stations = [
        {"name": "Big 80s Hits", "url": "u1", "votes": 900, "bitrate": 128},
        {"name": "SomaFM Underground 80s (128k MP3)", "url": "u2", "votes": 300, "bitrate": 128},
        {"name": "SomaFM Underground 80s (64k AAC)", "url": "u3", "votes": 50, "bitrate": 64},
        {"name": "Tinny 80s", "url": "u4", "votes": 5000, "bitrate": 48},
        {"name": "Loved 80s", "url": "u5", "votes": 2000, "bitrate": 192},
    ]
    names = [s["name"] for s in radio.rank(stations, ["80s"])]
    assert names == ["SomaFM Underground 80s (128k MP3)", "Loved 80s", "Big 80s Hits", "Tinny 80s"]


def test_curated_only_wins_when_it_fits():  # live: "play jazz" picked a spy-lounge channel tagged jazz
    stations = [{"name": "SomaFM Secret Agent (128k MP3)", "url": "a", "votes": 36000, "bitrate": 128},
                {"name": "Jazz24", "url": "b", "votes": 390, "bitrate": 256},
                {"name": "Smooth Jazz Hits", "url": "c", "votes": 900, "bitrate": 128}]
    assert [s["name"] for s in radio.rank(stations, ["jazz"])][0] == "Jazz24"



def test_close_spelling_is_played(setup):  # live 2026-11-30: "play some greatful dead" found nothing
    r, player = setup
    assert r.commands(T("play some greatful dead")) == "Playing Grateful Dead Radio."
    assert r.commands(T("play jaz")) == "Playing Jazz24."


def test_play_claim_without_a_station_says_so(setup):  # live: it said "I didn't change the music" instead
    r, player = setup
    r.commands(T("play jazz"))
    assert r.check(T("play some polka dubstep"), "Playing polka dubstep radio.") == \
        "Sorry, I couldn't find a polka dubstep station."



@pytest.mark.parametrize("query, candidate, ok", [
    ("greatful dead", "grateful dead", True), ("led zepplin", "led zeppelin", True), ("metalica", "metallica", True),
    ("clasical", "classical", True), ("polka dubstep", "post dubstep", False), ("jazz", "jazz funk", False)])
def test_close_enough(query, candidate, ok):
    assert radio.close_enough(query, candidate) == ok


def test_dropped_station_moves_to_the_next_and_says_so(setup, ctx):
    r, player = setup
    player.on_drop = None
    r.commands(T("play 80s music"))
    assert player.on_drop is not None  # the skill handles drops for this player
    r.dropped("headset", "Heart 80s")
    assert player.now == "80s Drive"
    assert [(n.text, n.source) for n in ctx.notices] == [("Heart 80s stopped. Playing 80s Drive.", "headset")]


def test_dropped_with_none_left_stops_and_says_so(setup, ctx):
    r, player = setup
    r.commands(T("play jazz"))
    r.dropped("headset", "Jazz24")
    assert not player.playing
    assert ctx.notices[-1].text == "Jazz24 stopped, and I couldn't find another jazz station that works."


def test_a_garbled_wake_word_before_stop_still_stops_music(setup):
    """2026-12-06 on the speaker: "Jarvis, stop" was heard as "service stop" and went to the model."""
    r, player = setup
    r.commands(T("play jazz"))
    assert r.commands(T("service stop")) == "" and not player.playing


def test_one_stray_word_before_stop_is_not_a_stop_when_nothing_plays(setup):
    r, _ = setup
    assert r.commands(T("bus stop")) is None


def test_a_garbled_wake_word_before_a_full_command_still_works(setup):
    """2026-12-06: "Jarvis, stop the music" was heard as "Carver, stop the music" and went to the slow model."""
    r, player = setup
    r.commands(T("play jazz"))
    assert r.commands(T("Carver, stop the music.")) == "" and not player.playing


# ----- requests the phrases miss, carried out from the per-turn router's decision (2026-12-07) -----
def routed(text, music, kind=""):
    t = T(text)
    t.decision = {"music": music, "music_kind": kind}  # what _route.decide(turn) would have returned
    return t


def test_router_turns_a_garbled_up_into_louder(setup):
    r, p = setup
    p.now = "Heart 80s"
    assert r.before_llm(routed("up.", "louder")) == ""  # done, silently, before the model could claim it
    assert p.level == pytest.approx(0.65)


def test_router_quieter_for_its_blasting(setup):
    r, p = setup
    p.now = "Heart 80s"
    assert r.before_llm(routed("Ugh, it's blasting.", "quieter")) == ""
    assert p.level == pytest.approx(0.35)


def test_router_plays_what_whisper_garbled(setup):
    r, p = setup
    assert r.before_llm(routed("Clay Jazz.", "play", "jazz")) == "Playing Jazz24."
    assert p.now == "Jazz24"


def test_router_not_found_leaves_it_to_the_model(setup):
    r, p = setup
    assert r.before_llm(routed("Play polka dubstep", "play", "polka dubstep")) is None
    assert p.now is None


def test_router_none_or_no_player_does_nothing(setup):
    r, p = setup
    p.now = "Heart 80s"
    assert r.before_llm(routed("what's the weather", "none")) is None
    t = routed("up.", "louder")
    t.source = "chat"  # no player on this front end
    assert r.before_llm(t) is None
    assert p.level == 0.5


def test_router_louder_with_nothing_playing_goes_to_the_model(setup):
    r, p = setup
    assert r.before_llm(routed("turn it up", "louder")) is None


# ----- the radio directory is down (2026-12-08) -----
def test_a_down_directory_falls_back_to_the_last_result_for_the_same_words(tmp_path, monkeypatch):
    from voiceloop.skills import radio as radio_mod
    cache = str(tmp_path / "radio_cache.json")
    d = radio_mod.Directory(cache)
    rows = [{"name": "SomaFM Underground 80s", "url": "https://x/u80s", "url_resolved": "https://x/u80s", "tags": "80s"}]
    monkeypatch.setattr(d, "_get", lambda path, params: rows)
    first = d.search(["80s"])
    assert first and first[0]["name"] == "SomaFM Underground 80s"

    def down(path, params):
        raise ConnectionError("radio directory unreachable: timed out")
    monkeypatch.setattr(d, "_get", down)
    assert d.search(["80s"]) == first                      # same words: the kept result
    with pytest.raises(ConnectionError):
        d.search(["polka"])                                # never searched: still an error, not a made-up list


def test_no_cache_file_means_no_fallback(monkeypatch):
    from voiceloop.skills import radio as radio_mod
    d = radio_mod.Directory(None)

    def down(path, params):
        raise ConnectionError("down")
    monkeypatch.setattr(d, "_get", down)
    with pytest.raises(ConnectionError):
        d.search(["80s"])


def test_the_lookup_gives_up_after_its_total_time(monkeypatch):
    from voiceloop.skills import radio as radio_mod
    calls, now = [], [0.0]
    monkeypatch.setattr(radio_mod.time, "time", lambda: now[0])

    def slow(req, timeout):
        calls.append(timeout)
        now[0] += radio_mod.LOOKUP_S + 1                   # the first mirror ate the whole budget
        raise TimeoutError("slow")
    monkeypatch.setattr(radio_mod.urllib.request, "urlopen", slow)
    with pytest.raises(ConnectionError):
        radio_mod.Directory()._get("/x", {})
    assert calls == [radio_mod.HOST_TIMEOUT_S]
