"""What the voice says: numbers read the way a person would (no audio made here)."""
import pytest

from voiceloop.speech.tts import spoken


@pytest.mark.parametrize("text,said", [
    ("Call +15555550123.", "Call plus one, five five five, five five five, zero one two three."),
    ("It's (555) 555-0123", "It's five five five, five five five, zero one two three"),
    ("555.555.0123 or 1-800-555-0199", "five five five, five five five, zero one two three or one, eight zero zero, "
                                       "five five five, zero one nine nine"),
    ("Dial 5555550123", "Dial five five five, five five five, zero one two three"),
    ("London: +44 20 7946 0958", "London: plus four four, two zero, seven nine four six, zero nine five eight"),
    ("Your code is 4815162.", "Your code is four eight one five one six two."),
])
def test_phone_numbers_and_codes_are_read_digit_by_digit(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text,said", [
    ("Born November 19, 1961, in Connecticut.", "Born November 19, nineteen sixty-one, in Connecticut."),
    ("In 2026 and 2005.", "In twenty twenty-six and two thousand five."),
    ("Built in 1900, rebuilt in 1907.", "Built in nineteen hundred, rebuilt in nineteen oh seven."),
    ("Music of the 1960s and the 2000s.", "Music of the nineteen sixties and the two thousands."),
    ("The 2025-2026 season.", "The twenty twenty-five to twenty twenty-six season."),
    ("From 1939–45.", "From nineteen thirty-nine to nineteen forty-five."),
    ("The year 1066.", "The year 1066."),  # outside 1100-2099: left to the voice
])
def test_years_are_said_like_years(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["It costs $1,250,000.", "About 3,400 people.", "Pi is 3.14159265.",
                                  "Score: 42 to 17.", "Mount Everest is 29,032 feet tall.", "That costs $1961.",
                                  "That's $12500000.", "Population 8000000 people.", "Up 1961% this year.",
                                  "It weighs 19.61 kilos."])
def test_ordinary_numbers_are_left_alone(text):
    assert spoken(text) == text
