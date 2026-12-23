"""Whether two author credits name the same person.

Embedded file tags, indexer releases and catalogs spell the same author in many
ways: "H.G. Wells", "H. G. Wells", "Wells, H. G.", "Herbert George Wells",
"Ursula K. LeGuin", "Gabriel Garcia Marquez", "Liu Cixin" / "Cixin Liu". Exact
string equality held every such download for review. These rules accept spelling
variants of one person while the surname must always agree, so a different author
with the same title still needs review.
"""

import re
import unicodedata

# Lower-case surname particles that belong to the surname ("Le Guin", "de la Mare").
PARTICLES = frozenset(
    {"al", "bin", "da", "das", "de", "del", "della", "den", "der", "di", "dos", "du", "el"}
    | {"ibn", "la", "le", "st", "saint", "ten", "ter", "van", "von", "y"}
)
# Generational suffixes: dropped for comparison, but Jr. and Sr. are different people.
SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
HONORIFICS = frozenset({"sir", "dame", "dr", "lord", "lady", "mr", "mrs", "ms", "prof"})
VOWELS = frozenset("aeiouy")
# "Terry Pratchett & Neil Gaiman", "A and B", "A; B", "A / B", "A - B": one credit naming
# several people (T15-2: "Raymond E. Feist - Janny Wurts"). A dash only separates with a
# space on both sides, so hyphenated surnames ("Faro-Reyes") stay one person.
_SEPARATORS = re.compile(r"\s*(?:;|&|/|\s[-\u2013\u2014]\s|\band\b|\bwith\b)\s*", re.IGNORECASE)


# Letters that Unicode does not decompose into a base letter and an accent.
_LETTERS = str.maketrans(
    {"ł": "l", "ø": "o", "đ": "d", "ı": "i", "æ": "ae", "œ": "oe", "ß": "ss", "þ": "th"}
)


def _plain(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold().translate(_LETTERS))
    return "".join(character for character in value if not unicodedata.combining(character))


# Abbreviated name words: "St. Exupéry" = "Saint-Exupéry", "Mt." = "Mount".
_NAME_WORDS = {"st": "saint", "ste": "sainte", "mt": "mount", "ft": "fort"}


def _tokens(text: str) -> list[str]:
    # Periods and hyphens separate parts ("h.g." -> h, g); apostrophes do not (O'Brien).
    found = re.findall(r"[^\W_]+", text.replace("'", "").replace("’", ""))
    return [_NAME_WORDS.get(token, token) for token in found]


def _merged(tokens: list[str]) -> tuple[tuple[str, ...], str]:
    """Given names and the surname, with particles joined to the surname."""
    end = len(tokens) - 1
    start = end
    while start > 1 and tokens[start - 1] in PARTICLES:
        start -= 1
    given = []
    for token in tokens[:start]:
        # "JRR", "HG": letters without a vowel are initials written together.
        if 1 < len(token) <= 3 and token.isalpha() and not set(token) & VOWELS:
            given.extend(token)
        else:
            given.append(token)
    return tuple(given), "".join(tokens[start:])


def _person(text: str):
    """(given names, surname, suffix) of one credit, or None when it cannot be read."""
    pieces = [piece for piece in (part.strip() for part in text.split(",")) if piece]
    suffix = None
    if len(pieces) > 1 and pieces[-1].replace(".", "") in SUFFIXES:
        suffix = pieces.pop().replace(".", "")
    if len(pieces) == 2:
        # "Wells, H. G." or "Le Guin, Ursula K.": surname first.
        pieces = [pieces[1], pieces[0]]
    elif len(pieces) != 1:
        return None
    tokens = _tokens(" ".join(pieces))
    while tokens and tokens[0] in HONORIFICS and len(tokens) > 1:
        tokens = tokens[1:]
    if len(tokens) > 1 and tokens[-1] in SUFFIXES:
        suffix = suffix or tokens.pop()
    if not tokens:
        return None
    given, surname = _merged(tokens)
    return given, surname, suffix


def _initial_agrees(left: str, right: str) -> bool:
    return (
        left == right
        or (len(left) == 1 and right.startswith(left))
        or (len(right) == 1 and left.startswith(right))
    )


def same_person(left: str, right: str) -> bool:
    a, b = _plain(left), _plain(right)
    if " ".join(a.split()) == " ".join(b.split()):
        return True
    if sorted(_tokens(a)) == sorted(_tokens(b)) and len(_tokens(a)) > 1:
        return True  # Order only: "Liu Cixin" / "Cixin Liu", "Wells H G" / "H G Wells".
    first, second = _person(a), _person(b)
    if first is None or second is None:
        return False
    (given_a, surname_a, suffix_a), (given_b, surname_b, suffix_b) = first, second
    if surname_a != surname_b or (suffix_a and suffix_b and suffix_a != suffix_b):
        return False
    if not given_a or not given_b:
        return not given_a and not given_b
    short, long = sorted((given_a, given_b), key=len)
    # First names must agree; the rest of the shorter form may skip middle names.
    if not _initial_agrees(short[0], long[0]):
        return False
    position = 1
    for name in short[1:]:
        while position < len(long) and not _initial_agrees(name, long[position]):
            position += 1
        if position == len(long):
            return False
        position += 1
    return True


def people(credits, *, comma_lists: bool) -> list[str]:
    """Split credits that name several people.

    A comma is ambiguous: "Neil Gaiman, Terry Pratchett" lists two people, while
    "Wells, H. G." is one person written surname first. Callers try both readings.
    """
    result = []
    for credit in credits or []:
        if not isinstance(credit, str):
            continue
        for part in _SEPARATORS.split(credit):
            if not part.strip():
                continue
            pieces = [piece.strip() for piece in part.split(",") if piece.strip()]
            if pieces and pieces[-1].replace(".", "").casefold() in SUFFIXES:
                pieces = pieces[:-1]  # "Kurt Vonnegut, Jr." stays one person.
            result.extend(pieces if comma_lists and len(pieces) > 1 else [part.strip()])
    return result


def authors_agree(expected, actual, *, allow_extra=False) -> bool:
    """Both credit lists name the same people, whatever the spelling.

    With allow_extra, the actual list may also name people the expected list omits
    (a co-credited narrator or translator); only where the caller already accepted a
    superset of the catalog authors. An extra author otherwise still needs review:
    it can mean a different, co-written book with the same title.
    """

    def covered(names, others):
        return all(any(same_person(name, other) for other in others) for name in names)

    for split_expected in (False, True):
        for split_actual in (False, True):
            wanted = people(expected, comma_lists=split_expected)
            found = people(actual, comma_lists=split_actual)
            if (
                wanted
                and found
                and covered(wanted, found)
                and (allow_extra or covered(found, wanted))
            ):
                return True
    return False


def credits_request(expected, actual, *, identified=False) -> bool:
    """T25-1 (2026-12-19; replaces the 2026-12-09 every-requested-author rule).

    A file or release credits the requested book when it names every catalog author, or,
    for a book with several catalog authors, when it names at least one of them in full
    and that one is the catalog's first-listed author or an edition identifier (ISBN or
    ASIN) of the book also matches (``identified``). Extra people are fine either way.
    The title must still agree; callers check that separately.
    """
    if authors_agree(expected, actual, allow_extra=True):
        return True
    for split_expected in (False, True):
        wanted = people(expected, comma_lists=split_expected)
        if len(wanted) < 2:
            continue
        for split_actual in (False, True):
            found = people(actual, comma_lists=split_actual)
            if not found:
                continue
            if any(same_person(wanted[0], name) for name in found):
                return True
            if identified and any(same_person(w, name) for w in wanted for name in found):
                return True
    return False
