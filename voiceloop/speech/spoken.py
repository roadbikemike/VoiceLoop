"""How an answer is said: text -> the words the voice should read. Every answer passes through `spoken()` just
before it is turned into audio (headset, typed chat with --speak, room speakers, timer notices), whatever skill or
the model wrote it. The voice reads symbols and abbreviations badly ("48°F" as "48 F", "1961" as "one thousand...").

Adding a rule: one entry in RULES (pattern + replacement, order matters) and a test in tests/test_spoken.py, both for
the fix and for text it must leave alone."""
import re

DIGITS = "zero one two three four five six seven eight nine".split()
# North American: +1 555 555 0123, (555) 555-0123, 555.555.0123, 5555550123
US_PHONE = re.compile(r"(?<![\w$.,])(\+)?(?:(1)[\s.-]?)?\(?(\d{3})\)?[\s.-]?(\d{3})[\s.-]?(\d{4})(?!\w)")
INTL_PHONE = re.compile(r"(?<![\w$])\+(\d{1,3})[\s.-]?((?:\d[\s.-]?){5,13}\d)(?!\w)")  # +44 20 7946 0958
LONG_NUMBER = re.compile(r"(?<![\w$.,])\d{7,}(?![\w])")  # codes, account numbers: no commas, 7+ digits
# 48°F, 48 °F, 48° F, 48 degrees F -> "48 degrees Fahrenheit" (the voice said the letter "F"); a bare F ("an F",
# "Apt 4F", "F-150") is left alone
UNITS = {"f": "Fahrenheit", "c": "Celsius"}
# "44.5 F", "44.5F", "40 F": a capital F or C straight after a number with a space or a decimal point is a temperature
# ("Apt 4F" has neither, so it is left alone)
BARE_UNIT = re.compile(r"(?<![\w.-])(\d+\.\d+\s?|\d+ )([FC])"
                       r"(?=\s*(?:[.,;:!?)]|$|\s(?:and|or|but|outside|inside|now|today|tonight|tomorrow|out|right)\b))")
# "61F", "-5F", "53F": the model's own shorthand, an F straight after a 2-3 digit number. Not after a word that makes it a
# label ("Apt 12F", "Seat 23F", "Row 14F"): a short guard list, since an address and a temperature look the same.
GLUED_F = re.compile(r"(?<![\w.$-])(-\d{1,3}|\d{2,3})F(?![\w-])", re.I)
LABELS = re.compile(r"\b(apt|apartment|unit|suite|room|seat|row|gate|floor|flight|terminal|section|rm|ste)\s$", re.I)


def _glued_f(m):
    if LABELS.search(m.string[:m.start()]):
        return m.group(0)
    return f"{m.group(1)} degrees Fahrenheit"


DEGREES = re.compile(r"(\d)(?:\s*[°º]\s*([FC])?|(\s*degrees?)\s+([FC]))(?![\w])", re.I)


ONES = DIGITS[:1] + "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen " \
    "sixteen seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
# a year: 1100-2099 on its own (not $1961, 1,961, 19.61 or 1961%); "1960s"; "2025-2026" / "2025–26" ranges
YEAR = r"(?:1[1-9]\d\d|20\d\d)"
YEAR_RE = re.compile(rf"(?<![\w$.,/])({YEAR})(s?)(?:\s*[-–]\s*({YEAR}|\d\d))?(?![\w%]|[.,]\d)")


def below_100(n):
    return ONES[n] if n < 20 else TENS[n // 10] + (f"-{ONES[n % 10]}" if n % 10 else "")


def year(y, plural=False):
    """1961 -> nineteen sixty-one, 2005 -> two thousand five, 2026 -> twenty twenty-six, 1900 -> nineteen hundred,
    1960s -> nineteen sixties, 2000s -> two thousands."""
    hi, lo = divmod(y, 100)
    if 2000 <= y < 2010:
        words = "two thousand" + (f" {ONES[lo]}" if lo else "")
    elif lo == 0:
        words = f"{below_100(hi)} hundred"
    elif lo < 10:
        words = f"{below_100(hi)} oh {ONES[lo]}"
    else:
        words = f"{below_100(hi)} {below_100(lo)}"
    if not plural:
        return words
    return words[:-1] + "ies" if words.endswith("y") else words + "s"


def _year(m):
    first, plural, second = m.groups()
    said = year(int(first), plural == "s")
    if second:
        end = int(second) if len(second) == 4 else int(first) // 100 * 100 + int(second)
        said += f" to {year(end)}"
    return said


def _degrees(m):
    n, sign_unit, word, word_unit = m.groups()
    if word:  # "48 degrees F" / "1 degree C": keep their word, spell the unit
        return f"{n}{word} {UNITS[word_unit.lower()]}"
    return f"{n} degrees" + (f" {UNITS[sign_unit.lower()]}" if sign_unit else "")


def _bare_unit(m):
    return f"{m.group(1).strip()} degrees {UNITS[m.group(2).lower()]}"


def digits(s):
    return " ".join(DIGITS[int(c)] for c in s)


def _us(m):
    plus, one, *rest = m.groups()
    return ("plus " if plus else "") + ", ".join(digits(g) for g in ([one] if one else []) + rest)


def _intl(m):
    groups = [g for g in re.split(r"[\s.-]", m.group(2)) if g]
    if len(groups) == 1:  # no spacing given: read in threes
        groups = [groups[0][i:i + 3] for i in range(0, len(groups[0]), 3)]
    return "plus " + ", ".join(digits(g) for g in [m.group(1)] + groups)


MONTHS = "_ January February March April May June July August September October November December".split()
MONTH_ABBR = {m[:3]: m for m in MONTHS[1:]} | {"Sept": "September"}


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def keep_end(m, said):
    """A rule that swallowed an abbreviation's final dot ("7 a.m.", "10 mi.") puts it back at the end of a sentence."""
    return said + ("." if m.group().endswith(".") and not m.string[m.end():].strip() else "")


# 2026-11-30, 11/30/2026, 11/30/26 -> "November 30th, 2026" (the voice said "slash"); the year is then said as a year
ISO_DATE = re.compile(r"(?<![\w-])(\d{4})-(\d\d)-(\d\d)(?![\w-])")
US_DATE = re.compile(r"(?<![\w/.])(\d{1,2})/(\d{1,2})/(\d{4}|\d\d)(?![\w/])")


def date(y, mo, d):
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{MONTHS[mo]} {ordinal(d)}" + (f", {y}" if y else "")


def _iso(m):
    return date(m.group(1), int(m.group(2)), int(m.group(3))) or m.group()


def _us_date(m):
    y = m.group(3)
    if len(y) == 2:
        y = str((2000 if int(y) < 70 else 1900) + int(y))
    return date(y, int(m.group(1)), int(m.group(2))) or m.group()


# 1/2 -> one half, 2 3/4 -> 2 and three quarters, 24/7; a month/day without a year (12/25) -> December 25th
DENOMINATORS = {2: ("half", "halves"), 3: ("third", "thirds"), 4: ("quarter", "quarters"), 5: ("fifth", "fifths"),
                6: ("sixth", "sixths"), 8: ("eighth", "eighths"), 10: ("tenth", "tenths"), 16: ("sixteenth", "sixteenths")}
SLASH = re.compile(r"(?<![\w/.])(?:(\d+)\s+)?(\d{1,2})/(\d{1,2})(?![\w/]|\.\d)")


def _slash(m):
    whole, a, b = m.group(1), int(m.group(2)), int(m.group(3))
    if a < b and b in DENOMINATORS:
        one, many = DENOMINATORS[b]
        if whole:
            return f"{whole} and {'a' if a == 1 else ONES[a]} {one if a == 1 else many}"
        return f"{ONES[a]} {one if a == 1 else many}"
    lead = f"{whole} " if whole else ""
    if (a, b) == (24, 7):
        return lead + "twenty-four seven"
    return lead + (date(None, a, b) or f"{a}/{b}")


# 7:45 pm -> 7 45 PM, 7:00 a.m. -> 7 AM, 3:05 -> 3 oh 5, 3:00 -> 3 o'clock (the voice said "seven zero zero")
TIME = re.compile(r"(?<![\w:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])(?:\s?([AaPp])\.?\s?[Mm]\b\.?)?")
AMPM = re.compile(r"(?<=\d)\s?([AaPp])\.\s?[Mm]\.?(?!\w)")  # 7 a.m. -> 7 AM


def _time(m):
    h, mm, ap = m.group(1), m.group(2), m.group(3)
    said = str(int(h))
    if mm == "00":
        said += "" if ap else (" hundred" if int(h) > 12 else " o'clock")
    else:
        said += f" oh {int(mm)}" if mm[0] == "0" else f" {mm}"
    return keep_end(m, said + (f" {ap.upper()}M" if ap else ""))


# 45-0, 50-60, $5-$10 -> "45 to 0" (the voice said "dash"); not phone numbers (done first) or 555-0123
NUM = r"(?:0|[1-9]\d*)(?:\.\d+)?"
RANGE = re.compile(rf"(?<![\w.,:/$-])(\$?)({NUM})\s*[-–]\s*\$?({NUM})(?![\w/]|[.,]\d|\s*[-–]\s*\d)")

# $4.99 -> 4 dollars and 99 cents, $1.2 million / $5M -> 1.2 million dollars (the voice said "dollar four point...")
PRICE = re.compile(r"\$(\d+(?:,\d{3})*)(\.\d+)?(?:\s*(thousand|million|billion|trillion)\b|(k|K|M|B|bn)\b)?")
SCALE = {"k": "thousand", "m": "million", "b": "billion", "bn": "billion"}


def _price(m):
    n, dec, scale, short = m.groups()
    scale = scale or SCALE.get((short or "").lower())
    if scale:
        return f"{n}{dec or ''} {scale} dollars"
    if dec and len(dec) == 3:
        cents = int(dec[1:])
        if n == "0":
            return f"{cents} cent{'s' if cents != 1 else ''}"
        if cents:
            return f"{n} dollar{'s' if n != '1' else ''} and {cents} cent{'s' if cents != 1 else ''}"
        dec = None
    return f"{n}{dec or ''} dollar{'s' if n != '1' or dec else ''}"


# Nov 30 / Nov. 30 -> November 30 (the voice said "nahv", "deck")
MONTH_SHORT = re.compile(r"\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\b\.?(?=\s+\d)")

# 12 mph -> 12 miles per hour, 10 mi. -> 10 miles (the voice said letters: "M P H", "K M", "ahz" for oz)
UNIT_WORDS = {"mph": "mile per hour", "MPH": "mile per hour", "kph": "kilometer per hour", "km/h": "kilometer per hour",
              "mpg": "mile per gallon", "km": "kilometer", "mi": "mile", "ft": "foot", "sq ft": "square foot",
              "oz": "ounce", "lb": "pound", "lbs": "pound", "kg": "kilogram", "cm": "centimeter", "mm": "millimeter",
              "ml": "milliliter", "mL": "milliliter", "kWh": "kilowatt hour", "hr": "hour", "hrs": "hour",
              "min": "minute", "mins": "minute", "sec": "second", "secs": "second"}
PLURAL = {"mile per hour": "miles per hour", "kilometer per hour": "kilometers per hour",
          "mile per gallon": "miles per gallon", "foot": "feet", "square foot": "square feet"}
UNIT = re.compile(r"(?<![\w.])(-?\d[\d,]*(?:\.\d+)?)\s?(" +
                  "|".join(sorted(map(re.escape, UNIT_WORDS), key=len, reverse=True)) + r")(?![\w/])\.?")


def _unit(m):
    n, word = m.group(1), UNIT_WORDS[m.group(2)]
    if n not in ("1", "-1"):
        word = PLURAL.get(word, word + "s")
    return keep_end(m, f"{n} {word}")


ABBREVIATIONS = [(re.compile(r"\bvs\.?(?=\s)"), "versus"), (re.compile(r"\be\.g\.(?=[\s,])"), "for example"),
                 (re.compile(r"\bi\.e\.(?=[\s,])"), "that is"), (re.compile(r"\bapprox\.(?=\s)"), "about"),
                 (re.compile(r"\bMt\.(?=\s)"), "Mount"), (re.compile(r"#(?=\d)"), "number ")]

# The answer is cut into sentences for the voice before these rules run: a "." after these is not a sentence end
NO_SPLIT = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|St|Mt|vs|approx|No|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)|"
                      r"\be\.g|\bi\.e)\.$")


STREET = {"St": "Street", "Rd": "Road", "Ave": "Avenue", "Av": "Avenue", "Dr": "Drive", "Ln": "Lane", "Ct": "Court",
          "Blvd": "Boulevard", "Pkwy": "Parkway", "Hwy": "Highway", "Cir": "Circle", "Pl": "Place", "Ter": "Terrace",
          "Trl": "Trail", "Tr": "Trail", "Pike": "Pike", "Sq": "Square", "Cv": "Cove", "Xing": "Crossing", "Pt": "Point",
          "Holw": "Hollow", "Rdg": "Ridge", "Run": "Run", "Way": "Way", "Loop": "Loop", "Pass": "Pass", "Path": "Path"}
STREET_WORDS = ("Street Road Avenue Drive Lane Court Boulevard Parkway Highway Circle Place Terrace Trail Square Cove "
                "Crossing Point Hollow Ridge Row Alley").split()
COMPASS = {"N": "North", "S": "South", "E": "East", "W": "West", "NE": "Northeast", "NW": "Northwest",
           "SE": "Southeast", "SW": "Southwest"}
# "4821 Juniper Trl": a house number, an optional direction, 1-4 capitalised words (or "3rd"), then a street type
ADDRESS = re.compile(r"(?<![\w$.,])(\d{1,5})\s+(?:(N|S|E|W|NE|NW|SE|SW|North|South|East|West)\.?\s+)?"
                     r"((?:[A-Z][a-z]+|\d+(?:st|nd|rd|th))(?:\s+[A-Z][a-z]+){0,3}?)\s+"
                     rf"({'|'.join(sorted(set(STREET) | set(STREET_WORDS), key=len, reverse=True))})\b(\.(?=\s*,))?")
STATES = dict(zip(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA "
    "RI SC SD TN TX UT VT VA WA WV WI WY DC".split(),
    ["Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware", "Florida",
     "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine",
     "Maryland", "Massachusetts", "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada",
     "New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma",
     "Oregon", "Pennsylvania", "Rhode Island", "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah", "Vermont",
     "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming", "DC"]))
# "Millbrook, KS 67000" / "Denver, CO.": after a capitalised place name and a comma. Without a ZIP code, two-letter
# words that are also English (OK, IN, ME, OR, HI) are left alone.
STATE_ZIP = re.compile(r"(?<=[a-z]), (?!(?:OK|IN|ME|OR|HI)(?!\s+\d{5}))(" + "|".join(STATES) + r")(?:\s+(\d{5})(?:-\d{4})?)?(?=[\s.,;!?]|$)")


def house_number(n):
    """How people say a house number: 123 'one twenty-three', 4821 'forty-eight twenty-one', 1005 'ten oh five'."""
    if n < 100:
        return str(n)
    if n >= 10000:
        return f"{ONES[n // 10000]} {house_number(n % 10000)}" if n % 10000 >= 1000 else digits(str(n))
    high, low = divmod(n, 100)
    if low == 0:
        return f"{ONES[high // 10]} thousand" if high % 10 == 0 else f"{below_100(high)} hundred"
    return f"{below_100(high)} {'oh ' + ONES[low] if low < 10 else below_100(low)}"


def _address(m):
    num, way, name, kind = m.group(1), m.group(2), m.group(3), m.group(4)
    way = (COMPASS.get(way, way) + " ") if way else ""
    return f"{house_number(int(num))} {way}{name} {STREET.get(kind, kind)}"


def _state(m):
    if not m.group(2) and m.string[:m.start()].endswith(STATES[m.group(1)]):
        return m.group()  # "Michigan, MI." already says it
    return f", {STATES[m.group(1)]}"  # the ZIP code is not spoken (founder 2026-11-30); text and Telegram keep it


def _long_number(m):  # round numbers ("8000000 people") stay numbers; codes rarely end in 000
    return m.group() if m.group().endswith("000") else digits(m.group())


# google.com, www.weather.gov -> "google dot com" (the voice stopped at the dot as if the sentence ended): a "." with
# no space before two or more lowercase letters. "3.5", "e.g.", "a.m." and "done. Next" do not match.
DOT = re.compile(r"(?<=[A-Za-z0-9-])\.(?=[a-z]{2,}(?![A-Za-z]))")


# In order: each rule sees the text the ones before it left (phone numbers before ranges, dates before years,
# years before prices so "$1961" is never "nineteen sixty-one dollars").
RULES = [
    (DOT, " dot "),
    (ADDRESS, _address),
    (STATE_ZIP, _state),
    (DEGREES, _degrees),
    (GLUED_F, _glued_f),
    (BARE_UNIT, _bare_unit),
    (US_PHONE, _us),
    (INTL_PHONE, _intl),
    (LONG_NUMBER, _long_number),
    (ISO_DATE, _iso),
    (US_DATE, _us_date),
    (TIME, _time),
    (AMPM, lambda m: keep_end(m, f" {m.group(1).upper()}M")),
    (MONTH_SHORT, lambda m: MONTH_ABBR[m.group(1)[:3]] if m.group(1) != "Sept" else "September"),
    (SLASH, _slash),
    (YEAR_RE, _year),
    (RANGE, lambda m: f"{m.group(1)}{m.group(2)} to {m.group(1)}{m.group(3)}"),
    (PRICE, _price),
    (UNIT, _unit),
] + ABBREVIATIONS


def spoken(text):
    """Text as the voice should read it: every rule in RULES, in order."""
    for pattern, replacement in RULES:
        text = pattern.sub(replacement, text)
    return text
