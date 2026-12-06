"""What the voice says: numbers, dates, units and symbols read the way a person would (no audio made here)."""
import pytest

from voiceloop.speech.spoken import spoken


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


@pytest.mark.parametrize("text", ["About 3,400 people.", "Pi is 3.14159265.", "Score: 42 to 17.",
                                  "Mount Everest is 29,032 feet tall.", "Population 8000000 people.",
                                  "Up 1961% this year.", "It weighs 19.61 kilos."])
def test_ordinary_numbers_are_left_alone(text):
    assert spoken(text) == text


@pytest.mark.parametrize("text,said", [
    ("A high of 48°F and a low of 36°F.", "A high of 48 degrees Fahrenheit and a low of 36 degrees Fahrenheit."),
    ("Weather Station Temperature: 45.5 °F", "Weather Station Temperature: 45.5 degrees Fahrenheit"),
    ("It's 48° F outside.", "It's 48 degrees Fahrenheit outside."),
    ("Around 48 degrees F today.", "Around 48 degrees Fahrenheit today."),
    ("Water boils at 100°C.", "Water boils at 100 degrees Celsius."),
    ("It's -5°F tonight.", "It's -5 degrees Fahrenheit tonight."),
    ("About 72°.", "About 72 degrees."),
    ("It is 44.5 F outside.", "It is 44.5 degrees Fahrenheit outside."),
    ("High 40 F, low 28 F.", "High 40 degrees Fahrenheit, low 28 degrees Fahrenheit."),
    ("It is 44.5F now.", "It is 44.5 degrees Fahrenheit now."),
    ("Apt 4F is upstairs.", "Apt 4F is upstairs."),
    ("It is currently 61F in Springfield.", "It is currently 61 degrees Fahrenheit in Springfield."),
    ("Expect a high of 53F with light rain.", "Expect a high of 53 degrees Fahrenheit with light rain."),
    ("Lows near -5F tonight.", "Lows near -5 degrees Fahrenheit tonight."),
    ("Apt 12F is upstairs.", "Apt 12F is upstairs."),
    ("Seat 23F is a window.", "Seat 23F is a window."),
    ("The F-150 is for sale.", "The F-150 is for sale."),
    ("A 90 degree angle.", "A 90 degree angle."),
])
def test_temperature_units_are_said_in_full(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["He got an F on the test.", "Apartment 4F.", "A Ford F-150.", "Press F5.",
                                  "Vitamin C and 5 C batteries."])
def test_a_lone_f_or_c_is_left_alone(text):
    assert spoken(text) == text


@pytest.mark.parametrize("text,said", [
    # prices were left alone before 2026-11-30; these keep the old guards: no year, no digit by digit
    ("It costs $1,250,000.", "It costs 1,250,000 dollars."),
    ("That costs $1961.", "That costs 1961 dollars."),
    ("That's $12500000.", "That's 12500000 dollars."),
    ("It costs $4.99.", "It costs 4 dollars and 99 cents."),
    ("Just $1 or $1.00, and $0.50 or $0.01.", "Just 1 dollar or 1 dollar, and 50 cents or 1 cent."),
    ("About $1.2 million.", "About 1.2 million dollars."),
    ("A $5M deal and a $50k salary.", "A 5 million dollars deal and a 50 thousand dollars salary."),
    ("Gas is $3.459 a gallon.", "Gas is 3.459 dollars a gallon."),
    ("Tickets are $5-$10.", "Tickets are 5 dollars to 10 dollars."),
])
def test_prices_are_said_in_dollars(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text,said", [
    ("Ohio State won 45-0.", "Ohio State won 45 to 0."),
    ("Highs of 50-60 today.", "Highs of 50 to 60 today."),
    ("Highs 50–60°F.", "Highs 50 to 60 degrees Fahrenheit."),
    ("Rated 4.5-5 stars.", "Rated 4.5 to 5 stars."),
    ("Open 9-5 on weekdays.", "Open 9 to 5 on weekdays."),
])
def test_ranges_and_scores_say_to(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["Call 555-0123.", "COVID-19 cases.", "A Ford F-150.", "Route 66-A.",
                                  "Low of -5 tonight.", "Version 2.1.3 is out."])
def test_dashes_that_are_not_ranges_are_left_alone(text):
    assert spoken(text) == text


@pytest.mark.parametrize("text,said", [
    ("At 7:00 a.m. tomorrow.", "At 7 AM tomorrow."),
    ("It starts at 7:45 pm.", "It starts at 7 45 PM."),
    ("Kickoff is 3:30 PM, then 8:05.", "Kickoff is 3 30 PM, then 8 oh 5."),
    ("Meet at 3:00.", "Meet at 3 o'clock."),
    ("The train leaves at 14:00.", "The train leaves at 14 hundred."),
    ("Up at 6 a.m.", "Up at 6 AM."),
    ("John 3:16 says.", "John 3 16 says."),  # "John three sixteen": how people say it
    ("From 9am to 5 p.m. daily.", "From 9am to 5 PM daily."),
])
def test_times_are_said_like_times(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["He ran 2:45:30 in the marathon.", "A ratio of 16:9.",
                                  "Version 1.12:30"])
def test_colons_that_are_not_clock_times_are_left_alone(text):
    assert spoken(text) == text


@pytest.mark.parametrize("text,said", [
    ("On 11/30/2026.", "On November 30th, twenty twenty-six."),
    ("Due 3/1/26.", "Due March 1st, twenty twenty-six."),
    ("Released 2026-11-30.", "Released November 30th, twenty twenty-six."),
    ("Since 2/22/1961.", "Since February 22nd, nineteen sixty-one."),
    ("Christmas is 12/25.", "Christmas is December 25th."),
    ("On Nov. 30 and Dec 25, 2026.", "On November 30 and December 25, twenty twenty-six."),
    ("Starting Sept 3.", "Starting September 3."),
])
def test_dates_are_said_like_dates(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["Jan is my friend.", "A Mar-a-Lago trip.", "Score 13/12/99 points.",
                                  "Born on 31/31/2020."])
def test_things_that_only_look_like_dates_are_left_alone(text):
    assert spoken(text) == text


@pytest.mark.parametrize("text,said", [
    ("Add 1/2 cup of sugar.", "Add one half cup of sugar."),
    ("Use 3/4 inch screws.", "Use three quarters inch screws."),
    ("About 2 1/2 hours.", "About 2 and a half hours."),
    ("It's 1 3/4 miles.", "It's 1 and three quarters miles."),
    ("Open 24/7.", "Open twenty-four seven."),
    ("Only 2/3 of them.", "Only two thirds of them."),
])
def test_fractions_are_said_as_words(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text,said", [
    ("Wind 12 mph.", "Wind 12 miles per hour."),
    ("Wind 1 mph, gusts to 20 MPH.", "Wind 1 mile per hour, gusts to 20 miles per hour."),
    ("It's 5 km away, or 3.1 mi.", "It's 5 kilometers away, or 3.1 miles."),
    ("He is 6 ft tall.", "He is 6 feet tall."),
    ("Weighs 3 lbs, about 1.4 kg.", "Weighs 3 pounds, about 1.4 kilograms."),
    ("Add 2.5 oz and 1 oz.", "Add 2.5 ounces and 1 ounce."),
    ("Drive 100 km/h for 2 hrs, then 15 mins.", "Drive 100 kilometers per hour for 2 hours, then 15 minutes."),
    ("Uses 30 kWh a day, gets 32 mpg.", "Uses 30 kilowatt hours a day, gets 32 miles per gallon."),
    ("A 1,200 sq ft house.", "A 1,200 square feet house."),
    ("A 3ft ladder.", "A 3 feet ladder."),
])
def test_units_are_said_in_full(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["Look in the min and max columns.", "The kg and lb buttons.", "Michigan, MI."])
def test_unit_letters_without_a_number_are_left_alone(text):
    assert spoken(text) == text


@pytest.mark.parametrize("text,said", [
    ("Ohio State vs. Michigan.", "Ohio State versus Michigan."),
    ("Ohio State vs Michigan.", "Ohio State versus Michigan."),
    ("Fruit, e.g. apples.", "Fruit, for example apples."),
    ("The big one, i.e., the sun.", "The big one, that is, the sun."),
    ("It is approx. 5 hours.", "It is about 5 hours."),
    ("Climb Mt. Everest.", "Climb Mount Everest."),
    ("They are #1 in the poll.", "They are number 1 in the poll."),
])
def test_abbreviations_are_said_in_full(text, said):
    assert spoken(text) == said


# ----- street addresses (2026-11-30, written before the code: "4821" was read "four thousand eight hundred...") -----
@pytest.mark.parametrize("text,said", [
    # ZIP codes are not spoken (founder's choice, 2026-11-30, after hearing "four five three three five")
    ("4821 Juniper Trl, Millbrook, KS 67000", "forty-eight twenty-one Juniper Trail, Millbrook, Kansas"),
    ("Millbrook, KS 67000-1234, listed today", "Millbrook, Kansas, listed today"),
    ("It's at 123 Main St.", "It's at one twenty-three Main Street."),
    ("1005 N Oak Ave", "ten oh five North Oak Avenue"),
    ("1200 Elm Rd is listed", "twelve hundred Elm Road is listed"),
    ("2000 Lake Shore Dr", "two thousand Lake Shore Drive"),
    ("12345 Old Mill Ln", "one twenty-three forty-five Old Mill Lane"),
    ("105 W 3rd Street", "one oh five West 3rd Street"),
    ("12 Oak Street", "12 Oak Street"),
    ("The price on 4821 Juniper Trl., Millbrook is $625,000.",
     "The price on forty-eight twenty-one Juniper Trail, Millbrook is 625,000 dollars."),
    ("Denver, CO.", "Denver, Colorado."),
])
def test_street_addresses(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", [
    "St. Louis is nice", "Dr. Smith said 4821 people came", "OK, 300 people came.", "Fine, OK.",
    "In 2010 Kansas passed it", "Turn left in 300 feet"])
def test_not_addresses(text):
    from voiceloop.speech import spoken as mod
    assert mod.ADDRESS.search(text) is None and mod.STATE_ZIP.search(text) is None


@pytest.mark.parametrize("text, said", [
    ("Go to google.com.", "Go to google dot com."),
    ("See www.weather.gov for more.", "See www dot weather dot gov for more."),
    ("Amazon.com, then docs.python.org", "Amazon dot com, then docs dot python dot org"),
])
def test_web_addresses_say_dot(text, said):
    assert spoken(text) == said


@pytest.mark.parametrize("text", ["It is 3.5 miles away.", "Yes. then we go.", "Done.Next one.", "Use a.m. or p.m. times."])
def test_other_dots_are_left_alone(text):
    assert spoken(text) == text


def test_unit_letters_in_a_web_address_are_not_a_unit():
    assert spoken("Visit mph.org") == "Visit mph dot org"
