"""Catalog-backed series labels shared by release and downloaded-file matching."""

import re
from decimal import Decimal
from functools import wraps

from app.domain.catalog_titles import display_title
from app.domain.title_matching import catalog_title_base, exact_title_key


def position_key(value):
    value = str(value if value is not None else "").strip()
    return Decimal(value) if re.fullmatch(r"\d{1,4}(?:\.\d{1,4})?", value) else None


def series_name(value):
    """Only presentation wrappers are optional, not words inside a series name."""
    value = display_title(value)
    value = re.sub(r"^(?:the|a|an)\s+", "", value)
    return re.sub(r"\s+(?:saga|series)$", "", value).strip()


# Spelled-out positions ("Book Seven"), only inside a known series note.
WORD_POSITIONS = {
    word: index
    for index, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty".split(),
        start=1,
    )
}


def note_position(value):
    """A numeric position or canonical Roman numeral, only inside a known series note."""
    position = position_key(value)
    if position is not None:
        return position
    if value in WORD_POSITIONS:
        return Decimal(WORD_POSITIONS[value])
    if not value or not re.fullmatch(
        r"m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})", value
    ):
        return None
    numbers = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total, previous = 0, 0
    for letter in reversed(value):
        number = numbers[letter]
        total += -number if number < previous else number
        previous = number
    return Decimal(total)


def series_note_agrees(note, series, *, require_position=False):
    # Preserve punctuation until numbers have been checked: 5.5 is not 5,
    # and 1-3 is a collection, not a single position.
    note = display_title(note)
    for entry in series:
        name = series_name(entry.get("name", ""))
        if not name:
            continue
        match = re.search(rf"(?<!\w){re.escape(name)}(?!\w)", note)
        if not match:
            continue
        remainder = note[: match.start()] + " " + note[match.end() :]
        # Brackets only wrap the note or its number ("[Zombie Rules 07]", "Series [07]",
        # "(Series, Book 7)"); they are never part of a position (#116). Removing them
        # keeps every other character, so "07] [Retail" and "01-03" still fail below.
        remainder = re.sub(r"[\[\](){}]", " ", remainder)
        remainder = re.sub(
            r"\b(?:a|an|the|of|trilogy|duology|quartet|saga|series|cycle|book|bk|volume|vol|no|"
            r"nr|number)\b\.?",
            " ",
            remainder,
        ).strip(" ,:;#|")
        if not remainder and not require_position:
            return True
        position = note_position(remainder)
        if position is not None and position == position_key(entry.get("position")):
            return True
    return False


def _or_catalog_base(match=None, **base_options):
    """Also try the catalog title without its alternate title or series label (item 5):
    "We Are Legion (We Are Bob)" is matched as "We Are Legion" too. Returns the catalog
    title form that matched. ``base_options`` apply to that second try only."""
    if match is None:
        return lambda function: _or_catalog_base(function, **base_options)

    @wraps(match)
    def wrapper(value, work, **options):
        found = match(value, work, **options)
        base = catalog_title_base(work.get("title") or "")
        if found is None and base is not None:
            found = match(value, {**work, "title": base}, **{**options, **base_options})
        return found

    return wrapper


@_or_catalog_base
def title_outside_series_note(value, work):
    """Strip only a known series annotation after the complete catalog title."""
    title = display_title(work["title"])
    value = display_title(value)
    if not title:
        return None
    series = [entry for entry in work.get("series", []) if isinstance(entry, dict)]
    for boundary in re.finditer(r"\(|\[|:|\s[-–—]\s", value):
        # Compare the complete title before interpreting its annotation. Keep
        # connector/punctuation equivalence without omitting actual subtitles.
        if exact_title_key(value[: boundary.start()]) != exact_title_key(title):
            continue
        suffix = value[boundary.start() :]
        if (suffix.startswith("(") and suffix.endswith(")")) or (
            suffix.startswith("[") and suffix.endswith("]")
        ):
            note = suffix[1:-1]
        elif suffix.startswith(":"):
            note = suffix[1:]
        elif re.match(r"\s[-–—]\s", suffix):
            note = suffix[3:]
        else:
            continue
        if series_note_agrees(note, series):
            return title
    return None


@_or_catalog_base
def title_outside_series_prefix(value, work):
    """Keep the complete title; remove only a catalog-backed series/position prefix."""
    title, value = display_title(work["title"]), display_title(value)
    if not title:
        return None
    series = [entry for entry in work.get("series", []) if isinstance(entry, dict)]
    for boundary in re.finditer(r"\s*[:–—|-]\s*|\s+", value):
        rest = value[boundary.end() :]
        # The rest may itself carry an allowed alternate title or series label:
        # "Bobiverse 01 - We Are Legion (We Are Bob)" (item 5, live file forms).
        if exact_title_key(rest) != exact_title_key(title) and (
            title_with_extra_part(rest, {**work, "title": title}) is None
        ):
            continue
        note = value[: boundary.start()].strip()
        if series_note_agrees(note, series, require_position=True):
            return title
    return None


# Item 11 (2026-12-11): after the complete requested title, a subtitle or series
# label may be extra. Content words name a different work; a bare volume label or a
# "Part" is partial content; a position must agree with the saved series.
_EXTRA_BOUNDARY = re.compile(r"\s*:\s*|\s+[-–—]\s+|\s*;\s*or,?\s+|\s*\(")
_CONTENT_PART = re.compile(
    r"\b(?:summary|study guide|workbook|companion|abridged|adaptation|graphic novel|box set|"
    r"omnibus|sequel|dramati[sz]ed|retold|young readers|translated|translation|"
    r"translator['’]?s|collection|anthology|excerpt|sample|preview|part|parts)\b"
)
_POSITION_PART = re.compile(r"(?:#\s*|\b(?:book|bk|volume|vol|no|number)\.?\s+)([\w.]+)")
_LABEL_WORDS = re.compile(
    r"\b(?:a|an|the|of|trilogy|duology|quartet|saga|series|cycle|book|bk|volume|vol|no|"
    r"number)\b\.?"
)


# "Bobiverse 1", "Bobiverse, 01": a series name and one position, with no "Book" or "#".
_BARE_SERIES_PART = re.compile(r"^(?P<name>[^\W\d_][^\d]*?)[\s,]+(?P<position>\d{1,3}(?:\.\d)?)$")


def extra_part_allowed(part, series, *, series_label_only=False, identified=False):
    """A subtitle or series label after the complete title that names the same book.

    ``identified``: the file's identifier already names an edition of the requested book,
    so a bare series label ("Bobiverse 1") needs no saved series to back it.
    """
    part = display_title(part).strip(" ()[]")
    if not part or _CONTENT_PART.search(part):
        return False
    # A bare series label proves the book when it is the saved series at its saved
    # position, or when an identifier already proves the edition.
    if series and series_note_agrees(part, series, require_position=True):
        return True
    if identified and not series and (bare := _BARE_SERIES_PART.match(part)):
        return bool(_LABEL_WORDS.sub(" ", bare["name"]).strip())
    positions = [note_position(value.strip(".")) for value in _POSITION_PART.findall(part)]
    if series_label_only and not positions:
        return False
    if positions:
        # A series label. With a saved series it must name that series at its saved
        # position (another series, or an unknown saved position, is not proof).
        if series:
            return series_note_agrees(part, series, require_position=True)
        # No saved series: it must name a series ("Book 2" alone is a volume label).
        if any(position is None for position in positions) or len(set(positions)) != 1:
            return False
        name = _LABEL_WORDS.sub(" ", _POSITION_PART.sub(" ", part))
        return bool(re.search(r"[^\W\d_]", name))
    # A descriptive subtitle; any number in it could be a volume or a different work.
    return not re.search(r"\d", part)


# Edition and format labels that may trail any title ("(English Edition)", "[Retail]").
_EDITION_PART = re.compile(
    r"^(?:(?:english|us|uk|kindle|ebook|e-book|epub|digital|retail|special|anniversary|"
    r"revised|expanded|updated)\s*)+(?:edition|ed\.?|version)?$|^(?:retail|epub|mobi|azw3?)$"
)
# One extra part: "(...)" or ": ..." / " - ..." / "; or, ..." up to the next part.
_PART = re.compile(
    r"\s*\((?P<bracket>[^()]+)\)|(?:\s*:\s*|\s+[-–—]\s+|\s*;\s*or,?\s+)"
    r"(?P<text>[^():]+?)(?=\s*\(|\s*:|\s+[-–—]\s+|$)"
)


def _extra_parts(rest):
    """The parts after the complete title, or None when the rest is not made of parts."""
    parts, position = [], 0
    while position < len(rest):
        found = _PART.match(rest, position)
        if not found or found.end() == position:
            return None
        parts.append((found.group("bracket") or found.group("text")).strip())
        position = found.end()
    return parts


def _parts_allowed(parts, series, series_label_only, identified=False):
    """Every part names the same book: at most one descriptive subtitle (an alternate
    title), series labels that agree, and edition/format labels."""
    parts = [part for part in parts if not _EDITION_PART.match(display_title(part).strip())]
    if not parts:
        return True
    descriptive = 0
    for part in parts:
        if not extra_part_allowed(
            part, series, series_label_only=series_label_only, identified=identified
        ):
            return False
        text = display_title(part).strip(" ()[]")
        labelled = (
            _POSITION_PART.search(text)
            or (series and series_note_agrees(text, series, require_position=True))
            or (identified and not series and _BARE_SERIES_PART.match(text))
        )
        descriptive += not labelled
    return descriptive <= 1


# The catalog's own alternate title already is the book's subtitle: a file that gives a
# different descriptive subtitle names another book, so only a series label may be extra.
@_or_catalog_base(series_label_only=True)
def title_with_extra_part(value, work, *, series_label_only=False, identified=False):
    """The complete requested title followed by allowed subtitles or series labels.

    Live forms (item 5): "We Are Legion (We Are Bob) (Bobiverse Book 1)", "We Are Legion
    (We Are Bob): Bobiverse, Book 1", "... (Bobiverse 1)" with the saved series.
    """
    original = (value or "").lower()
    title, value = display_title(work["title"]), display_title(value)
    if not title or not value:
        return None
    if exact_title_key(value) == exact_title_key(title):
        # display_title already removed a label such as ": A Novel"; it also removes
        # "(Abridged)", which is different content.
        return None if _CONTENT_PART.search(original) else title
    series = [entry for entry in work.get("series", []) if isinstance(entry, dict)]
    for boundary in _EXTRA_BOUNDARY.finditer(value):
        if exact_title_key(value[: boundary.start()]) != exact_title_key(title):
            continue
        parts = _extra_parts(value[boundary.start() :])
        if parts and _parts_allowed(parts, series, series_label_only, identified):
            return title
    return None
    if exact_title_key(value) == exact_title_key(title):
        # display_title already removed a label such as ": A Novel"; it also removes
        # "(Abridged)", which is different content.
        return None if _CONTENT_PART.search(original) else title
    series = [entry for entry in work.get("series", []) if isinstance(entry, dict)]
    for boundary in _EXTRA_BOUNDARY.finditer(value):
        if exact_title_key(value[: boundary.start()]) != exact_title_key(title):
            continue
        part = value[boundary.end() :]
        if boundary.group().strip().startswith("(") and not part.endswith(")"):
            continue
        if extra_part_allowed(
            part.rstrip(")") if boundary.group().strip() == "(" else part,
            series,
            series_label_only=series_label_only,
        ):
            return title
    return None
