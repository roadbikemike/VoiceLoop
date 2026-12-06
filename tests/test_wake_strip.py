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
