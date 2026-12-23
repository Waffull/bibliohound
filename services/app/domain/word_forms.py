"""Every common way of writing the same words, for titles and names (0.9.3, case D).

Files, indexers and catalogs write one title in many ways: "Dr." / "Doctor", "St." /
"Saint", "&" / "and", "20,000" / "Twenty Thousand", "Part II" / "Part 2", "Colour" /
"Color", "H.G." / "H. G.", "Spider-Man" / "Spiderman", "Time Machine, The" / "The Time
Machine". This module compares two texts word by word, in order, accepting any of those
forms. It is a general rule, not a list of known books: the tables below hold word
forms, never titles.

Comparison:
1. Words: case, accents and punctuation are ignored; "&" between words is "and"; an
   apostrophe joins its word ("Ender's" = "Enders").
2. Number phrases become digits ("one hundred and one" = 101, "Fifth" = "5th",
   "Nineteen Eighty-Four" = 1984); digit groups lose their separators ("20,000").
3. UK/US spellings become one spelling ("colour" = "color", "centre" = "center").
4. A word with several readings matches any of them: abbreviations ("St." = Saint or
   Street) and Roman numerals (letter or number, so "Part II" = "Part 2" while
   "Malcolm X" still equals "Malcolm X").
5. One leading article is optional, also when written after the title ("Time
   Machine, The").
6. Spacing is ignored: the words are compared as one run of letters, in order.
"""

import re
import unicodedata
from functools import cache

# Letters that Unicode does not decompose into a base letter and an accent.
LETTERS = str.maketrans(
    {"ł": "l", "ø": "o", "đ": "d", "ı": "i", "æ": "ae", "œ": "oe", "ß": "ss", "þ": "th"}
)
ARTICLES = frozenset({"the", "a", "an"})

# Each group lists one word's forms; the first entry is its canonical form. A form may
# belong to several groups ("st" is Saint or Street): it then matches each of them.
ABBREVIATIONS = (
    ("and", "n"),
    ("doctor", "dr"),
    ("drive", "dr"),
    ("mister", "mr"),
    ("missus", "mrs"),
    ("miss", "ms"),
    ("saint", "st"),
    ("sainte", "ste"),
    ("street", "st"),
    ("mount", "mt"),
    ("mountain", "mtn"),
    ("fort", "ft"),
    ("professor", "prof"),
    ("captain", "capt", "cpt"),
    ("general", "gen"),
    ("colonel", "col"),
    ("lieutenant", "lt", "lieut"),
    ("sergeant", "sgt"),
    ("corporal", "cpl"),
    ("private", "pvt"),
    ("major", "maj"),
    ("admiral", "adm"),
    ("commander", "cmdr", "cdr"),
    ("governor", "gov"),
    ("president", "pres"),
    ("reverend", "rev"),
    ("father", "fr"),
    ("honorable", "hon"),
    ("madame", "mme"),
    ("mademoiselle", "mlle"),
    ("junior", "jr"),
    ("senior", "sr"),
    ("company", "co"),
    ("corporation", "corp"),
    ("incorporated", "inc"),
    ("limited", "ltd"),
    ("brothers", "bros"),
    ("department", "dept"),
    ("government", "govt"),
    ("university", "univ"),
    ("international", "intl"),
    ("national", "natl"),
    ("association", "assn"),
    ("number", "no", "nr", "num"),
    ("volume", "vol"),
    ("chapter", "ch", "chap"),
    ("book", "bk"),
    ("part", "pt"),
    ("edition", "ed", "edn"),
    ("illustrated", "illus"),
    ("versus", "vs", "v"),
    ("avenue", "ave"),
    ("road", "rd"),
    ("boulevard", "blvd"),
    ("square", "sq"),
    ("christmas", "xmas"),
    ("okay", "ok"),
    ("television", "tv"),
)
_FORMS: dict[str, frozenset[str]] = {}
_CANONICAL: dict[str, str] = {}
for _group in ABBREVIATIONS:
    for _word in _group:
        _FORMS[_word] = _FORMS.get(_word, frozenset({_word})) | {_group[0]}
        _CANONICAL.setdefault(_word, _group[0])

# UK/US spellings that no suffix rule covers. Both sides map to the second spelling.
SPELLINGS = {
    "grey": "gray",
    "greys": "grays",
    "plough": "plow",
    "ploughs": "plows",
    "ploughed": "plowed",
    "programme": "program",
    "programmes": "programs",
    "cheque": "check",
    "cheques": "checks",
    "chequered": "checkered",
    "tyre": "tire",
    "tyres": "tires",
    "kerb": "curb",
    "aluminium": "aluminum",
    "mould": "mold",
    "moulds": "molds",
    "mouldy": "moldy",
    "smoulder": "smolder",
    "smouldering": "smoldering",
    "sceptic": "skeptic",
    "sceptical": "skeptical",
    "pyjamas": "pajamas",
    "moustache": "mustache",
    "judgement": "judgment",
    "acknowledgement": "acknowledgment",
    "ageing": "aging",
    "artefact": "artifact",
    "artefacts": "artifacts",
    "cosy": "cozy",
    "draught": "draft",
    "draughts": "drafts",
    "gaol": "jail",
    "licence": "license",
    "defence": "defense",
    "offence": "offense",
    "pretence": "pretense",
    "practise": "practice",
    "jewellery": "jewelry",
    "manoeuvre": "maneuver",
    "manoeuvres": "maneuvers",
    "encyclopaedia": "encyclopedia",
    "mediaeval": "medieval",
    "archaeology": "archeology",
    "archaeologist": "archeologist",
    "anaemia": "anemia",
    "paediatric": "pediatric",
    "haemorrhage": "hemorrhage",
    "oesophagus": "esophagus",
    "oestrogen": "estrogen",
    "foetus": "fetus",
    "whilst": "while",
    "amongst": "among",
}
# Verbs whose final l doubles in UK spelling ("travelled", "marvellous").
DOUBLED_L = frozenset(
    {
        "travel", "model", "cancel", "label", "level", "signal", "fuel", "jewel", "marvel",
        "quarrel", "counsel", "dial", "duel", "rival", "tunnel", "total", "channel", "panel",
        "pencil", "shovel", "snorkel", "yodel", "grovel", "revel", "unravel", "equal",
        "libel", "barrel", "dishevel", "enamel", "gravel",
    }
)  # fmt: skip
# Suffix rules. The stem must have three letters or more, so short words such as
# "four", "hour", "your" and "tour" are never changed.
_SUFFIXES = (
    (re.compile(r"^([a-z]{3,}?)our(s|ed|ing|ite|ites|able|er|ers|ful|less|ism|ist|ists|ly)?$"),
     r"\1or\2"),
    (re.compile(r"^([a-z]{3,}?)is(e|es|ed|ing|er|ers|ation|ations|ational)$"), r"\1iz\2"),
    (re.compile(r"^([a-z]{3,}?)ys(e|es|ed|ing|er|ers)$"), r"\1yz\2"),
    (re.compile(r"^([a-z]{2,}[^aeiou])re(s)?$"), r"\1er\2"),
    (re.compile(r"^([a-z]{3,}?)ogue(s)?$"), r"\1og\2"),
)  # fmt: skip
_DOUBLED = re.compile(r"^([a-z]+?)l(ed|ing|er|ers|ous|ously)$")


def spelling(word: str) -> str:
    """One spelling for UK and US forms of the same word."""
    if word in SPELLINGS:
        return SPELLINGS[word]
    if (doubled := _DOUBLED.match(word)) and doubled.group(1) in DOUBLED_L:
        return doubled.group(1) + doubled.group(2)
    for pattern, replacement in _SUFFIXES:
        if pattern.match(word):
            return pattern.sub(replacement, word)
    return word


_UNITS = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    word: 10 * value
    for value, word in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2
    )
}
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17,
    "eighteenth": 18, "nineteenth": 19, "twentieth": 20, "thirtieth": 30, "fortieth": 40,
    "fiftieth": 50, "sixtieth": 60, "seventieth": 70, "eightieth": 80, "ninetieth": 90,
}  # fmt: skip
_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}
_SCALE_ORDINALS = {"hundredth": 100, "thousandth": 1000, "millionth": 10**6}
_DIGIT_ORDINAL = re.compile(r"^(\d+)(?:st|nd|rd|th)$")
_ROMAN = re.compile(r"^m{0,3}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$")
_ROMAN_VALUES = {"m": 1000, "d": 500, "c": 100, "l": 50, "x": 10, "v": 5, "i": 1}


def _roman(word: str) -> int | None:
    if not word or not _ROMAN.match(word):
        return None
    total = 0
    for index, letter in enumerate(word):
        value = _ROMAN_VALUES[letter]
        following = _ROMAN_VALUES[word[index + 1]] if index + 1 < len(word) else 0
        total += -value if value < following else value
    return total


def _read_number(words: list[str], start: int):
    """(value, is ordinal, plain two-digit group, words used) of a number phrase, or None."""
    total = current = 0
    index, seen, last = start, False, None
    plain = True  # Only units, teens and tens: may be half of a year ("nineteen | eighty-four").
    if words[index] == "a" and index + 1 < len(words) and words[index + 1] in _SCALES:
        index, current, seen, last = index + 1, 1, True, "unit"
    while index < len(words):
        word = words[index]
        if word in _UNITS and last not in {"unit", "teen"}:
            value = _UNITS[word]
            if last == "tens" and not 1 <= value <= 9:
                break
            current += value
            last = "unit" if value < 10 else "teen"
        elif word in _TENS and last not in {"unit", "teen", "tens"}:
            current += _TENS[word]
            last = "tens"
        elif word in _ORDINALS and last not in {"unit", "teen"}:
            value = _ORDINALS[word]
            if last == "tens" and not 1 <= value <= 9:
                break
            return total + current + value, True, plain, index + 1 - start
        elif word in _SCALE_ORDINALS and seen:
            return total + (current or 1) * _SCALE_ORDINALS[word], True, False, index + 1 - start
        elif word in _SCALES and (seen or word == "hundred"):
            plain = False
            if word == "hundred":
                current = (current or 1) * 100
            else:
                total += (current or 1) * _SCALES[word]
                current = 0
            last = "scale"
        elif (
            word == "and"
            and last == "scale"
            and index + 1 < len(words)
            and (words[index + 1] in _UNITS or words[index + 1] in _TENS)
        ):
            index += 1
            continue
        else:
            break
        seen = True
        index += 1
    if not seen:
        return None
    return total + current, False, plain, index - start


def _numbers(words: list[str]) -> list[str]:
    result, plain_values = [], []
    index = 0
    while index < len(words):
        if digits := _DIGIT_ORDINAL.match(words[index]):
            result.append(str(int(digits.group(1))) + "th")
            plain_values.append(None)
            index += 1
            continue
        if words[index].isdigit():
            result.append(str(int(words[index])) if len(words[index]) < 19 else words[index])
            plain_values.append(None)
            index += 1
            continue
        found = _read_number(words, index)
        if not found:
            result.append(words[index])
            plain_values.append(None)
            index += 1
            continue
        value, ordinal, plain, used = found
        previous = plain_values[-1] if plain_values else None
        # Year style: "Nineteen Eighty-Four" = 1984, "Twenty Twenty" = 2020.
        if not ordinal and plain and previous is not None and 10 <= previous <= 99 and value <= 99:
            result[-1] = str(previous * 100 + value)
            plain_values[-1] = None
        else:
            result.append(str(value) + ("th" if ordinal else ""))
            plain_values.append(value if plain and not ordinal and value >= 10 else None)
        index += used
    return result


def words(value: str) -> list[str]:
    """The words of a text, in order, with numbers as digits and one spelling per word."""
    text = unicodedata.normalize("NFKD", (value or "").casefold().translate(LETTERS))
    text = "".join(character for character in text if not unicodedata.combining(character))
    text = re.sub(r"(?<=\d)[,.](?=\d{3}(?!\d))", "", text)  # "20,000" -> 20000
    text = re.sub(r"['’`ʼ]", "", text)  # "Ender's" -> "enders", "O'Brien" -> "obrien"
    text = re.sub(r"#(?=\s*\d)", " number ", text)
    # "&" between words is "and"; inside a word ("AT&T") it stays part of the word.
    text = re.sub(r"(?<![^\W_])&(?![^\W_])", " and ", text)
    tokens = re.findall(r"[^\W_]+", text)
    return [spelling(token) if token.isalpha() else token for token in _numbers(tokens)]


def uninverted(value: str) -> str:
    """ "Time Machine, The" -> "Time Machine", also before a subtitle or bracket."""
    return re.sub(
        r",\s*(?:the|a|an)\s*(?=$|[:(\[]|\s[-–]\s)", "", value or "", flags=re.IGNORECASE
    ).strip()


def abbreviations(word: str) -> frozenset[str]:
    """A word and its abbreviated or written-out forms, without numeral readings."""
    return _FORMS.get(word, frozenset({word}))


def forms(word: str) -> frozenset[str]:
    """Every reading of one word: itself, abbreviation expansions, a Roman numeral's value."""
    result = _FORMS.get(word, frozenset({word}))
    if (number := _roman(word)) is not None:
        result = result | {str(number)}
    return result


def canonical(word: str) -> str:
    """One deterministic form, for keys. Ambiguous abbreviations take their first group."""
    return _CANONICAL.get(word, word)


def without_article(tokens: list[str]) -> list[str]:
    return tokens[1:] if len(tokens) > 1 and tokens[0] in ARTICLES else tokens


def key(value: str) -> str:
    """A deterministic key: same words in canonical form, leading article dropped."""
    return " ".join(canonical(word) for word in without_article(words(uninverted(value))))


def same_words(left: str, right: str, *, articles: bool = True) -> bool:
    """Both texts are the same words in the same order, in any of their written forms."""
    a, b = words(uninverted(left)), words(uninverted(right))
    if articles:
        a, b = without_article(a), without_article(b)
    if not a or not b:
        return False
    return _aligned(tuple(forms(word) for word in a), tuple(forms(word) for word in b))


def _aligned(a: tuple[frozenset[str], ...], b: tuple[frozenset[str], ...]) -> bool:
    """Whether some choice of forms spells both word lists as the same letters.

    Spacing is ignored ("spider man" = "spiderman"), word order is kept. Memoized over
    (word index, unmatched rest of the current word) on each side.
    """

    @cache
    def go(i: int, rest_a: str, j: int, rest_b: str) -> bool:
        if not rest_a and i < len(a):
            return any(go(i + 1, form, j, rest_b) for form in a[i])
        if not rest_b and j < len(b):
            return any(go(i, rest_a, j + 1, form) for form in b[j])
        if not rest_a or not rest_b:
            return not rest_a and not rest_b and i == len(a) and j == len(b)
        size = min(len(rest_a), len(rest_b))
        if rest_a[:size] != rest_b[:size]:
            return False
        return go(i, rest_a[size:], j, rest_b[size:])

    return go(0, "", 0, "")
