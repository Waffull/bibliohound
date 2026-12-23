# The test.35 matcher (c688eee), kept for the replay's regression baseline (T36).
"""Evidence-first book matching (fork, 2026-12-20).

One question for every place that asks "is this the requested book?": a release name, a
downloaded file's tags, a library item. It looks for the catalog title and a catalog author
anywhere in the text, ignores everything it does not recognise, and refuses only for a
real disqualifier. Self-contained: standard library only, no app imports.

    verdict = match(Candidate(text="Raymond E Feist - [Riftwar] - Midkemia (epub)"), book)
    verdict.accepted, verdict.reason
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# --- normalisation -------------------------------------------------------------------------

_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}  # fmt: skip
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7"}
ARTICLES = {"the", "a", "an"}


_LANG_CODES = {
    "en": "en", "eng": "en", "english": "en", "de": "de", "ger": "de", "deu": "de",
    "german": "de", "deutsch": "de", "fr": "fr", "fre": "fr", "fra": "fr", "french": "fr",
    "es": "es", "spa": "es", "spanish": "es", "it": "it", "ita": "it", "italian": "it",
    "nl": "nl", "dut": "nl", "nld": "nl", "dutch": "nl", "pl": "pl", "pol": "pl",
    "polish": "pl", "ru": "ru", "rus": "ru", "russian": "ru", "pt": "pt", "por": "pt",
    "portuguese": "pt", "sv": "sv", "swe": "sv", "swedish": "sv",
}  # fmt: skip


def lang_code(value) -> str | None:
    """'en', 'eng', 'English', 'en-US' -> 'en'; unknown -> the first two letters."""
    if not value or not isinstance(value, str):
        return None
    v = value.strip().casefold().replace("_", "-").split("-")[0]
    return _LANG_CODES.get(v) or (v[:2] if v.isalpha() and len(v) >= 2 else None)


def tokens(text: str) -> list[str]:
    """Lower case, no diacritics, '&' as 'and', apostrophes dropped, every other
    non-alphanumeric character (dots, dashes, underscores, brackets, slashes) a separator."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    text = text.replace("&", " and ").replace("+", " and ")
    text = re.sub(r"['\u2019`]", "", text)
    return re.findall(r"[a-z0-9]+", text)


def _find(seq: list[str], part: list[str], start: int = 0) -> int:
    """Index of ``part`` as a contiguous run in ``seq`` (from ``start``), else -1."""
    if not part:
        return -1
    for i in range(start, len(seq) - len(part) + 1):
        if seq[i : i + len(part)] == part:
            return i
    return -1


def _spans(seq, part):
    found, i = [], _find(seq, part)
    while i >= 0:
        found.append((i, i + len(part)))
        i = _find(seq, part, i + 1)
    return found


# --- the catalog side ----------------------------------------------------------------------


@dataclass
class Book:
    title: str
    authors: list[str]  # catalog order: the first is the lead author
    series: list[tuple[str, str | None]] = field(default_factory=list)  # (name, position)
    identifiers: set[str] = field(default_factory=set)  # ISBN-13/ISBN-10/ASIN, bare
    language: str | None = None  # "en"
    alternate_titles: list[str] = field(default_factory=list)
    # Other catalog titles by the same authors or in the same series: what the name must
    # NOT be (the catalog knows them; BiblioHound already loads them for series packs).
    siblings: list[str] = field(default_factory=list)
    is_collection: bool = False
    is_study_guide: bool = False  # the request is itself a study guide (title or type)
    # Every series name the catalog knows: such a name followed by a number is a label.
    known_series: set[str] = field(default_factory=set)


@dataclass
class Candidate:
    text: str  # release name, file title, or library item title (+ path when useful)
    authors: list[str] = field(default_factory=list)  # structured credits (MAM, OPF, ABS)
    identifiers: set[str] = field(default_factory=set)  # from the file/OPF or the indexer
    language: str | None = None


@dataclass
class Verdict:
    accepted: bool
    reason: str
    title_span: tuple[int, int] | None = None
    authors: list[str] = field(default_factory=list)
    identified: bool = False


# --- title and author evidence -------------------------------------------------------------


def title_forms(book: Book) -> list[list[str]]:
    """The full title, the title without a leading article, the main title before a colon
    or a parenthesised alternate ("We Are Legion (We Are Bob)"), and alternate titles."""
    forms = []
    for value in [book.title, *book.alternate_titles]:
        base = tokens(value)
        forms.append(base)
        main = re.split(r"\s*[:(\[]", value, maxsplit=1)[0]
        others = {tuple(tokens(s)) for s in book.siblings}
        # A one-word main title ("Atmosphere") counts unless the catalog has a book with
        # exactly that title ("Krondor" for "Krondor: The Betrayal") (T35).
        rest = tokens(value[len(main) :])
        numbered = bool(rest) and rest[0] in _LABEL_WORDS | {"part", "pt"}  # "Volume Two"
        if (
            main != value
            and tokens(main)
            and not numbered
            and (len(tokens(main)) >= 2 or tuple(tokens(main)) not in others)
        ):
            forms.append(tokens(main))
        alt = re.search(r"\(([^()]+)\)", value)
        if alt and len(tokens(alt.group(1))) >= 2:
            forms.append(tokens(alt.group(1)))
    out = []
    for form in forms:
        for variant in (form, form[1:] if form and form[0] in ARTICLES else None):
            if variant and variant not in out:
                out.append(variant)
    return sorted(out, key=len, reverse=True)


def author_forms(author: str) -> list[list[str]]:
    """Given-first and surname-first, with and without initials. Never the surname alone."""
    full = tokens(author)
    # Initials are one form however written: "H.G." = "H. G." = "H G" = "HG".
    split = [x for w in full for x in (list(w) if len(w) <= 3 and w.isalpha() and not
             re.search(r"[aeiouy]", w) else [w])]  # fmt: skip
    initials = [w for w in split if len(w) == 1]
    joined = ["".join(initials)] + [w for w in split if len(w) > 1] if len(initials) > 1 else []
    core = [w for w in split if len(w) > 1]
    forms = []
    for value in (split, full, joined, core):
        if len(value) >= 2:
            forms += [value, value[-1:] + value[:-1]]
    if len(full) == 1:  # a one-name author ("Homer", "Plato"): the catalog says so
        forms.append(full)
    return [list(f) for f in dict.fromkeys(tuple(f) for f in forms)]


def credited(book: Book, cand: Candidate, seq: list[str], identified: bool) -> list[str]:
    """Catalog authors named in full, from structured credits first, else in the text."""
    found = []
    pool = [f for a in cand.authors for f in author_forms(a)] + [tokens(a) for a in cand.authors]
    for author in book.authors:
        forms = author_forms(author)
        # Structured credits (MAM's author field, OPF creators) decide when present: a
        # source that credits someone else is not overruled by the name.
        if pool:
            hit = any(p == f or [w for w in p if len(w) > 1] == f for p in pool for f in forms)
        else:
            hit = any(_find(seq, f) >= 0 for f in forms)
        if hit:
            found.append(author)
    return found


def authors_ok(book: Book, found: list[str], identified: bool) -> bool:
    """The author rule (T25-1): every author, or the lead author, or any author plus an ISBN."""
    if not found:
        return False
    return found[0] == book.authors[0] or len(found) == len(book.authors) or identified


# A requested title that is itself a collection (T25-2): its own collection words are labels.
COLLECTION_TITLE = re.compile(
    r"\b(?:saga|trilogy|duology|series|chronicles|omnibus|collection|box(?:ed)? set|bundle|"
    r"cycle|quartet|quintet)\b",
    re.IGNORECASE,
)

# --- disqualifiers -------------------------------------------------------------------------

_LANG = {
    "german": "de", "deutsch": "de", "ger": "de", "french": "fr", "francais": "fr",
    "fre": "fr", "spanish": "es", "espanol": "es", "spa": "es", "italian": "it",
    "italiano": "it", "ita": "it", "dutch": "nl", "nederlands": "nl", "polish": "pl",
    "russian": "ru", "hoerbuch": "de", "horbuch": "de", "ungekurzt": "de",
    "ungekuerzt": "de", "hoerspiel": "de", "horspiel": "de", "gekuerzt": "de",
}  # fmt: skip
# Function words that mark a title written in another language (two distinct ones needed).
_FUNCTION_WORDS = {
    "de": {"der", "die", "das", "dem", "den", "und", "von", "vom", "zum", "zur", "ein",
           "eine", "einer", "eines", "mit", "auf", "fur", "fuer", "uber", "ueber", "aus",
           "bei", "nach", "im", "ist", "nicht", "ich", "des"},
    "fr": {"le", "les", "du", "et", "une", "dans", "pour", "sur", "avec", "aux", "des"},
    "es": {"el", "los", "las", "del", "y", "una", "con", "por", "para"},
}  # fmt: skip
# Words that may sit right next to the title without being part of another title.
_NOISE = {
    "by", "read", "narrated", "narrator", "unabridged", "retail", "ebook", "ebooks",
    "audiobook", "audio", "epub", "mobi", "azw", "azw3", "pdf", "kepub", "m4b", "mp3", "aac",
    "flac", "cbz", "cbr", "txt", "rtf", "docx", "lit", "fb2", "eng", "en", "english", "us",
    "uk", "edition", "ed", "illustrated", "annotated", "kindle", "vbr", "hq", "repack",
    "proper", "scan", "ocr", "true", "nfo", "novel", "complete",
}  # fmt: skip
_GENRE = {"novel", "thriller", "mystery", "romance", "memoir", "novella", "story"}
_SERIES_WORDS = {"saga", "series", "cycle", "trilogy", "book", "bk", "vol", "volume", "no",
                 "chronicles", "duology", "quartet", "universe"}  # fmt: skip
_COLLECTION = re.compile(
    r"\b(?:box(?:ed)? set|omnibus|collection|anthology|complete series|bundle|"
    r"\d+ book(?:s)?|books? \d+ (?:to |and )?\d+|\d+ \d+ series)\b"
)
_PART = re.compile(r"\bpart (\d+)(?: of (\d+))?\b|\bpt (\d+)\b|\bpart\d+\b")
# Another work about or from the book, never the book itself. A dramatized recording is an
# audio edition of the book (the release profile's recording style decides), not here.
_CONTENT = re.compile(
    r"\b(?:summary|study guide|workbook|sample|excerpt|preview|analysis|cliffs ?notes|"
    r"sparknotes|abridged|graphic novels?|companion|comics?|"
    r"manga|cbr|cbz|"
    # works by others built on the book (T35): anthologies, retellings, adaptations, parody
    r"anthology|anthologies|inspired by|retold|retelling|adaptation|parody)\b"
)
_STUDY = re.compile(r"study guide|workbook|cliffs ?notes|sparknotes")
_RANGE = re.compile(r"(?<![\d.])(\d{1,2})\s*-\s*(\d{1,2})(?![\d.])")


def _token_offsets(raw: str) -> list[tuple[int, int]]:
    """Character spans of each token of ``tokens(raw)`` in ``raw`` (best effort; None-safe)."""
    norm = unicodedata.normalize("NFKD", raw or "")
    norm = "".join(ch for ch in norm if not unicodedata.combining(ch)).casefold()
    norm = norm.replace("&", "+")  # one character, a separator either way here
    norm = re.sub(r"['\u2019`]", "", norm)
    return [m.span() for m in re.finditer(r"[a-z0-9]+", norm)], norm


def _strong(gap: str, after: bool = False) -> bool:
    """A real break between the title and the next word. After the title, only brackets or a
    dash spaced on both sides: "Krondor- Tear", "Krondor-The", "Krondor: Tear" run on."""
    if after:
        return bool(re.search(r"[()\[\]{}|/+,;]|\s[-\u2013\u2014~]\s|\s{2}", gap))
    return bool(re.search(r"[()\[\]{}:;,|/+]|\s[-\u2013\u2014~]|[-\u2013\u2014~]\s|\s{2}", gap))


_CREDIT = {"by", "read", "narrated", "translated", "edited", "feat", "featuring", "ft",
           "performed", "adapted"}  # fmt: skip
_JOIN = {"and", "with"}
_NOT_NAME = ARTICLES | {"of", "in", "on", "to", "for", "from", "at", "my", "his", "her",
                        "their", "our", "is", "was", "who", "what", "how", "why", "when",
                        "and", "or", "but", "not", "no", "all", "this", "that"}  # fmt: skip
_EDITION = {"edition", "ed", "version", "printing", "reissue", "remaster", "remastered"}


def _segment_end(norm, offsets, i: int) -> int:
    """Index just past the last token of the segment that token ``i`` is in (segments are
    split by brackets, " - ", commas and similar; a colon does not end the title's segment)."""
    j = i + 1
    while j < len(offsets) and not _strong(norm[offsets[j - 1][1] : offsets[j][0]], True):
        j += 1
    return j


def _metadata_run(seq, i: int, end: int, book) -> bool:
    """T35 (redesign): the words from ``i`` to the segment end describe this
    copy, not another title: a credit, an edition phrase, a series label, a book number."""
    run = seq[i:end]
    word, nxt = run[0], run[1] if len(run) > 1 else ""
    if word in _CREDIT:  # "by ...", "read by ...", "narrated by ..."
        return True
    title = tokens(book.title)
    if title and run[: len(title)] == title:  # the title again: "Frank Herbert Dune Dune"
        return True
    if word in _JOIN:  # "and William R Forstchen": a co-author's name, not more title
        name = run[1:]
        authors = {w for a in book.authors for w in tokens(a)}
        if name and name[0] in authors:
            return True
        if (2 <= len(name) <= 4 and not set(name) & _NOT_NAME
                and any(len(w) == 1 for w in name[:-1])):  # a name with an initial  # fmt: skip
            return True
    if set(run[:5]) & _EDITION:  # "Revised edition (UK)", "Signet Classics edition"
        return True
    if word in {"a", "an"} and nxt in _GENRE:  # "A Novel"
        return True
    wanted = {_num(p) for _, p in book.series if p}
    nxt2 = run[2] if len(run) > 2 else ""
    if (
        word in _LABEL_WORDS
        and (nxt.isdigit() or nxt in _NUMBER_WORDS or nxt in _ROMAN)
        and (nxt2 == "of" or _num(nxt) in wanted)
    ):  # "Book Two of the Chaoswar Saga", or the saved position
        return True
    return bool(_series_label_at(seq, i, book))


def _neighbour(raw, seq, span, book, after: bool) -> str | None:
    """T35 (redesign): extra words are ignored unless they show a different
    work. Before the title nothing refuses here (author, series and imprint prefixes); only a
    catalog title ending in this one does (``disqualifier`` rule 2). After the title, inside
    its own segment, an unknown word is the start of an unknown subtitle (12-20 decision)."""
    if not after:
        return None
    offsets, norm = _token_offsets(raw)
    if len(offsets) != len(seq):
        return None
    i = span[1]
    if not 0 <= i < len(seq):
        return None
    gap = norm[offsets[span[1] - 1][1] : offsets[i][0]]
    if _strong(gap, True):
        return None
    word = seq[i]
    end = _segment_end(norm, offsets, i)
    if _metadata_run(seq, i, end, book):
        return None
    # A run of words then a book number is a series label even when the catalog does not
    # know the series: "Magician: The Riftwar Saga, Book 1", "Golden Son Red Rising Saga 2".
    if seq[i] not in _LABEL_WORDS and (
        _labelled(seq, end) or (seq[end - 1].isdigit() and set(seq[i:end]) & _SERIES_WORDS)
    ):
        return None
    for alt in book.alternate_titles:  # the start of a same-language edition's subtitle
        title_words = seq[span[0] : span[1]]
        a = tokens(alt)
        for t in (title_words, [w for w in title_words if w not in ARTICLES]):
            if len(a) > len(t) and a[: len(t)] == t and seq[i : i + 2] == a[len(t) : len(t) + 2]:
                return None
    if word.isdigit() or word in _NOISE or word in _LANG:
        return None
    if re.fullmatch(r"(19|20)\d\d|\d+(kbps|k)|v\d+", word):
        return None
    known = {w for a in book.authors for w in tokens(a)}  # "Magician Raymond E Feist"
    return None if word in known else word


# A subtitle that only labels the book ("A Novel", "Roman", "Bobiverse: Book 4").
_LABEL_SUBTITLE = re.compile(
    r"\b(?:a novel|novel|roman|a thriller|a mystery|book \d+|vol \d+|volume \d+|\d+)\b|"
    r"\b(?:series|saga|novel|thriller|mystery)\b"
)
_LABEL_WORDS = {"book", "bk", "vol", "volume", "no", "number", "nr"}


def _labelled(seq: list[str], end: int) -> bool:
    """A book number right after position ``end``: "Red Rising 03", "Bobiverse, Book 4"."""
    nxt = seq[end : end + 2]
    if nxt and nxt[0] in _LABEL_WORDS:
        nxt = nxt[1:]
    return bool(nxt) and (nxt[0].isdigit() or nxt[0] in _ROMAN) and len(nxt[0]) <= 3


def _series_label_at(seq: list[str], i: int, book: Book) -> int:
    """Length of a series label (a series name or catalog record name + a book number)
    starting at ``i``, else 0."""
    for name in [n for n, _ in book.series] + book.siblings:
        s = tokens(name)
        for core in (s, s[1:] if s and s[0] in ARTICLES else None):
            if core and seq[i : i + len(core)] == core and _labelled(seq, i + len(core)):
                return len(core)
    return 0


def _is_series(title: str, book: Book) -> bool:
    """A catalog record that is a series or collection, not one book."""
    key = " ".join(w for w in tokens(title) if w not in ARTICLES)
    names = {" ".join(w for w in tokens(n) if w not in ARTICLES)
             for n in [*book.known_series, *(n for n, _ in book.series)]}  # fmt: skip
    return key in names or bool(COLLECTION_TITLE.search(title))


def _num(value: str) -> str:
    value = _NUMBER_WORDS.get(value, _ROMAN.get(value, value))
    try:
        return str(float(value)).rstrip("0").rstrip(".")
    except ValueError:
        return value


def series_numbers(raw: str, seq: list[str], book: Book) -> set[str]:
    """Numbers the name puts right after (or before) one of the book's series names, plus a
    bracketed decimal index ("[01.00]")."""
    found = set()
    for name, _ in book.series:
        s = tokens(name)
        s = s[1:] if s and s[0] in ARTICLES else s
        for i, j in _spans(seq, s):
            nxt = seq[j : j + 2]
            if nxt and nxt[0] in {"book", "bk", "vol", "volume", "no", "number"}:
                nxt = nxt[1:]
            if nxt and (
                (nxt[0].isdigit() and len(nxt[0]) <= 3)
                or nxt[0] in _NUMBER_WORDS
                or nxt[0] in _ROMAN
            ):  # a year ("Dune (2014)") is not a book number
                found.add(_num(nxt[0]))
            elif i > 0 and seq[i - 1].isdigit() and len(seq[i - 1]) <= 2:
                found.add(_num(seq[i - 1]))
    for m in re.finditer(r"\[(\d{1,2}(?:\.\d{1,2})?)\]", raw):
        found.add(_num(m.group(1)))
    return found


def cand_raw_lower(raw: str) -> str:
    return (raw or "").casefold()


def disqualifier(
    raw: str,
    seq: list[str],
    span: tuple[int, int],
    book: Book,
    cand_language: str | None = None,
    *,
    languages: bool = True,
) -> str | None:
    text = " ".join(seq)
    outside = seq[: span[0]] + ["|"] + seq[span[1] :]
    labels: dict[str, int] = {}
    # 1. another book of the same author or series is named outside the matched title.
    for sibling in book.siblings:
        s = tokens(sibling)
        if len(s) >= 2 or (s and len(s[0]) > 3):
            core = s[1:] if s and s[0] in ARTICLES else s
            if _find(tokens(book.title), core) >= 0:
                continue
            for i, j in _spans(seq, core):
                inside = span[0] <= i < span[1] or span[0] < j <= span[1]
                if inside:
                    continue
                if seq[j : j + 1] and seq[j] in _SERIES_WORDS - {
                    "book",
                    "bk",
                    "vol",
                    "volume",
                    "no",
                }:
                    continue  # part of a series name: "Red Rising Saga 2 - Golden Son"
                if not _labelled(seq, j):
                    return f"names another book: {sibling!r}"
                if not _is_series(sibling, book):
                    labels.setdefault(sibling, i)
    # 1b. two or more catalog titles with book numbers ("Honoured Enemy, Book 1; Murder in
    # LaMut, Book 2") make a collection. One numbered title is the series label
    # ("[Red Rising 03] - Morning Star", "SpecOps (Expeditionary Force, Book 2)").
    if not book.is_collection and len(labels) >= 2:
        return f"a collection (names {len(labels) + 1} books)"
    # 2. the title is only the start of a longer, different catalog title (Krondor).
    after = seq[span[1] :]
    for sibling in book.siblings:
        s = tokens(sibling)
        t = seq[span[0] : span[1]]
        if len(s) > len(t) and s[: len(t)] == t and after[: len(s) - len(t)] == s[len(t) :]:
            return f"the title continues as another book: {sibling!r}"
    # 2a. the title is the end of a longer, different catalog title ("The Last Magician").
    before = seq[: span[0]]
    for sibling in book.siblings:
        s_ = tokens(sibling)
        t = seq[span[0] : span[1]]
        k = len(s_) - len(t)
        if k > 0 and s_[k:] == t and before[len(before) - k :] == s_[:k]:
            if not (s_[:k] and set(s_[:k]) <= ARTICLES):
                return f"the title is the end of another book: {sibling!r}"
    # 2b. the title runs on into more title words ("Krondor-The Betrayal", "Krondor Saga 03"),
    # or is the end of a longer title, even when that title is not in the catalog.
    wanted_pos = {_num(p) for _, p in book.series if p}
    if word := _neighbour(raw, seq, span, book, after=True):
        if not (wanted_pos and series_numbers(raw, seq, book) & wanted_pos):
            return f"the title continues ({word!r}...)"
    # 2c. a series or saga request followed by a book number names one book of it.
    if book.is_collection:
        nxt = [w for w in seq[span[1] : span[1] + 2] if w not in {"book", "bk", "vol", "no"}]
        count = seq[span[1] + 1 : span[1] + 2]  # "4 book bundle" describes the collection
        rng = seq[span[1] : span[1] + 2]  # "Darkwar Saga 01-03" is the range, so the set
        ranged = len(rng) == 2 and all(w.isdigit() for w in rng) and int(rng[0]) < int(rng[1])
        if (
            nxt
            and nxt[0].isdigit()
            and len(nxt[0]) <= 3
            and not ranged
            and not (count and count[0] in {"book", "books", "bundle", "set", "volume", "volumes"})
        ):
            return f"one book of the series ({nxt[0]}), not the collection"
    # 2d. a bracketed series label of another series ("Lantern (Other Coast Trilogy)") when
    # the book has a saved series and the label shares no word with it.
    if book.series:
        saved = {w for n, _ in book.series for w in tokens(n)} - ARTICLES - _SERIES_WORDS
        for m in re.finditer(r"[(\[]([^()\[\]]+)[)\]]", raw):
            words = tokens(m.group(1))
            if set(words) & {"saga", "trilogy", "series", "cycle", "chronicles", "duology"}:
                if not (set(words) & saved):
                    return f"another series ({m.group(1).strip()})"
    # 3. a different series number.
    wanted = {_num(p) for _, p in book.series if p}
    numbers = series_numbers(raw, seq, book)
    if wanted and numbers and not (numbers & wanted):
        return f"series number {', '.join(sorted(numbers))}, not {', '.join(sorted(wanted))}"
    # 4. a range or a collection, unless the request is the collection.
    if not book.is_collection:
        if _COLLECTION.search(text) and not _COLLECTION.search(" ".join(tokens(book.title))):
            return "a collection or box set"
        for m in _RANGE.finditer(raw):
            a, b = int(m.group(1)), int(m.group(2))
            if a < b and not re.search(r"(19|20)\d\d", m.group(0)):
                return f"a range of books ({a}-{b})"
    # 5. one part of the book.
    if _PART.search(text) and not _PART.search(" ".join(tokens(book.title))):
        return "one part of the book"
    # 6. another work: a summary, a sample, a study guide, an abridgement.
    # A study guide is accepted when the request is a study guide (like a collection);
    # summaries and samples are refused unless the request itself names that work.
    # Parity and checksum files are not the book (T35).
    if m := re.search(r"\.(par2|sfv|md5|nzb)\b|\bvol\d+\+\d+\b", cand_raw_lower(raw)):
        return f"not the book's files ({m.group(0).strip('.')})"
    # A dramatized (full-cast) recording is an audio edition of the book (T33).
    plain = re.sub(r"\b(?:dramati[sz]ed|full cast) adaptation\b", "", " ".join(outside))
    if (m := _CONTENT.search(plain)) and not (
        _CONTENT.search(" ".join(tokens(book.title)))
        or (book.is_study_guide and _STUDY.search(m.group(0)))
    ):
        return f"another work ({m.group(0)})"
    # 7. another language.
    if not languages:
        return None
    wanted_lang = lang_code(book.language) or "en"
    if (have := lang_code(cand_language)) and have != wanted_lang:
        return f"another language ({have})"
    langs = {_LANG[w] for w in outside if w in _LANG}
    title_words = set(tokens(book.title))
    for lang, words in _FUNCTION_WORDS.items():
        if len({w for w in outside if w in words and w not in title_words}) >= 2:
            langs.add(lang)
    if True:
        if langs and wanted_lang not in langs:
            return f"another language ({', '.join(sorted(langs))})"
    return None


# --- the one entry point -------------------------------------------------------------------


def match(cand: Candidate, book: Book, *, languages: bool = True) -> Verdict:
    """``languages=False`` leaves the language to a separate requirement (BiblioHound's release
    profile checks it), so a German edition of the right book is still the right book."""
    seq = tokens(cand.text)
    identified = bool(cand.identifiers & book.identifiers)
    span, hits = None, []
    for form in title_forms(book):
        hits = _spans(seq, form)
        if hits:
            span = hits[0]
            break
    if span is None and not identified:
        return Verdict(False, "title not found")
    found = credited(book, cand, seq, identified)
    if not authors_ok(book, found, identified):
        why = "no catalog author" if not found else "only a co-author, no ISBN"
        return Verdict(False, f"author: {why}", span, found, identified)
    have = lang_code(cand.language) if languages else None
    if have and have != (lang_code(book.language) or "en"):
        return Verdict(False, f"another language ({have})", span, found, identified)
    if span is None:  # an ISBN of this book, a catalog author, the title written otherwise
        return Verdict(True, "ISBN and author", None, found, identified)
    # Every place the title occurs ("Frank Herbert - Dune Book 1 - Dune"): one clean place
    # is enough; otherwise the first place's reason.
    problem = None
    for place in hits or [span]:
        why = disqualifier(cand.text, seq, place, book, cand.language, languages=languages)
        if why is None:
            return Verdict(True, "title and author", place, found, identified)
        problem = problem or why
    return Verdict(False, problem, span, found, identified)
