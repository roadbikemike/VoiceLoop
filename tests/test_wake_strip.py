import pytest

from voiceloop.frontends.listening import strip_wake


@pytest.mark.parametrize("heard,left", [  # misheard wake-word audio right after the speaker woke (2026-12-06 log)
    ("Jervis? What's my name?", "What's my name?"),
    ("He's Jervis.", ""),
    ("Hey, Darvins.", ""),
    ("Travis", ""),
    ("Garvis, what's the weather?", "what's the weather?"),
    ("Hey Garvis, what time is it?", "what time is it?"),
    ("Jarvis, what's two plus two?", "what's two plus two?"),  # spelt right: always stripped
])
def test_misheard_wake_word_is_dropped_right_after_waking(heard, left):
    assert strip_wake(heard, after_wake=True) == left


@pytest.mark.parametrize("heard", [
    "What's the weather today?", "Harvest time for tomatoes?", "Service hours for the library", "Marvin Gaye songs",
    "Hey there, what time is it?", "What time is it?", "Weather?", "Turn on the kitchen lights.",
])
def test_real_questions_are_never_cut_after_waking(heard):
    assert strip_wake(heard, after_wake=True) == heard


@pytest.mark.parametrize("heard", ["Jervis? What's my name?", "Travis", "He's Jervis."])
def test_only_right_after_waking_not_in_follow_ups(heard):
    assert strip_wake(heard) == heard
    assert strip_wake("Jarvis, what time is it?") == "what time is it?"


def test_strip_wake_by_position_drops_wake_pieces_only_inside_the_window():
    from voiceloop.frontends.listening import strip_wake_by_position as f
    W = lambda *a: [{"word": w, "start": s, "end": e} for w, s, e in a]
    assert f(W((" Vis", 0, .2), (" turn", .25, .4), (" off", .45, .6)), .5) == ("turn off", ["Vis"])
    assert f(W((" Travis,", 0, .3), (" stop.", .4, .7)), .5) == ("stop.", ["Travis,"])
    assert f(W((" Hey", 0, .1), (" Jervis,", .1, .4), (" stop.", .5, .8)), .5) == ("stop.", ["Hey", "Jervis,"])
    assert f(W((" Turn", 0, .2), (" off", .25, .4)), .5) == ("Turn off", [])        # a command word is not the wake word
    assert f(W((" Perfect.", 0, .3)), .5) == ("Perfect.", [])                        # nothing like it: kept for the caller
    # a wake-looking word that comes after the window is part of the command
    assert f(W((" turn", 0, .2), (" Jarvis", 1.2, 1.6)), .5) == ("turn Jarvis", [])
    assert f(W((" Vis", 1.0, 1.2), (" stop.", 1.3, 1.5)), .5) == ("Vis stop.", [])
