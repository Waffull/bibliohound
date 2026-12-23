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


def _core(words: list[str]) -> list[str]:
    """Without a leading article."""
    return words[1:] if len(words) > 1 and words[0] in ARTICLES else words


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
    # T37: other catalog books' places in a series: {series name: {position: title}}.
    series_positions: dict[str, dict[str, str]] = field(default_factory=dict)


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
    # T38 (test.37 item 2c): the name states a series number that no source confirms
    # for this book (it has no known place in any series). Set on accepted verdicts only;
    # automatic selection does not take such a release and says why.
    unconfirmed: str | None = None


# --- title and author evidence -------------------------------------------------------------


def title_forms(book: Book) -> list[list[str]]:
    """The full title, the title without a leading article, the main title before a colon
    or a parenthesised alternate ("We Are Legion (We Are Bob)"), and alternate titles."""
    forms = []
    # T38: a series name stored as an alternate title ("Conclave of
    # Shadows" on King of Foxes) is a label, never a title of this book.
    series_keys = {
        " ".join(w for w in tokens(n) if w not in ARTICLES)
        for n in [*(n for n, _ in book.series), *book.known_series, *book.series_positions]
    }
    alternates = [
        a for a in book.alternate_titles
        if " ".join(w for w in tokens(a) if w not in ARTICLES) not in series_keys
    ]  # fmt: skip
    for value in [book.title, *alternates]:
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
        # T39 (measure): an ampersand dropped from the name ("Jonathan Strange Mr Norrell").
        if "&" in value and len(base) >= 3:
            forms.append([w for w in base if w != "and"])
    out = []
    for form in forms:
        for variant in (form, form[1:] if form and form[0] in ARTICLES else None):
            if variant and variant not in out:
                out.append(variant)
    return sorted(out, key=len, reverse=True)


_PARTICLES = {"le", "la", "de", "du", "da", "di", "del", "della", "van", "von", "der", "den",
              "st", "mac", "ten", "ter", "dos", "das", "bin", "ibn"}  # fmt: skip


def author_forms(author: str, abbreviate: bool = True) -> list[list[str]]:
    """Given-first and surname-first, with and without initials. Never the surname alone."""
    full = tokens(author)
    # Initials are one form however written: "H.G." = "H. G." = "H G" = "HG".
    split = [x for w in full for x in (list(w) if len(w) <= 3 and w.isalpha() and not
             re.search(r"[aeiouy]", w) else [w])]  # fmt: skip
    initials = [w for w in split if len(w) == 1]
    joined = ["".join(initials)] + [w for w in split if len(w) > 1] if len(initials) > 1 else []
    core = [w for w in split if len(w) > 1]
    # Given names written as initials ("R.E. Feist", "RE Feist", "R. Feist"): 12-09 rule.
    given = split[:-1]
    abbrev = []
    if abbreviate and given and len(split[-1]) > 1:
        letters = [w[0] for w in given]
        abbrev = [letters + split[-1:], ["".join(letters)] + split[-1:], letters[:1] + split[-1:]]
    forms = []
    for value in (split, full, joined, core, *abbrev):
        if len(value) >= 2:
            forms += [value, value[-1:] + value[:-1]]
    # T39 (measure: "Moreno-Garcia, Silvia", "Le Guin, Ursula K."): a surname of several
    # words (hyphenated, or with a particle) moves as one when the name is inverted.
    words = author.split()
    surname = tokens(words[-1]) if words else []
    k = len(words) - 1
    while k > 1 and words[k - 1].lower().strip(".") in _PARTICLES:
        k -= 1
        surname = tokens(words[k]) + surname
    if len(surname) > 1 and k > 0:
        given_words = tokens(" ".join(words[:k]))
        forms.append(surname + given_words)
        forms.append(surname + [w for w in given_words if len(w) > 1])
    if len(full) == 1:  # a one-name author ("Homer", "Plato"): the catalog says so
        forms.append(full)
    return [list(f) for f in dict.fromkeys(tuple(f) for f in forms)]


def credited(book: Book, cand: Candidate, seq: list[str], identified: bool) -> list[str]:
    """Catalog authors named in full, from structured credits first, else in the text."""
    found = []
    # Credits as written (initials stripped below), never abbreviated: "Another Writer"
    # must not become "A Writer" and then "Writer".
    pool = [f for a in cand.authors for f in author_forms(a, False)]
    pool += [tokens(a) for a in cand.authors]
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
# T38: collection wording recognised generally, not from a fixed
# list of whole phrases: a count of books ("4-book", "3 novels", "2 in 1"), a set word
# (bundle, box set, omnibus, collection, compendium), "complete" + a set noun, or a range
# of books ("books 1-4", "volumes 1 to 3", "#1-3").
_SET_NOUN = (
    r"(?:series|saga|trilogy|duology|quartet|quintet|cycle|collection|works|novels|set|"
    r"chronicles|sequence)"
)
_COLLECTION = re.compile(
    r"\b(?:box(?:ed)? ?set|boxset|omnibus|omnibuses|collection|collected (?:works|novels|stories)|"
    r"compendium|anthology|bundle|\d+ ?(?:book|novel|volume|title|ebook)s?(?: (?:set|bundle|box|"
    r"collection|series|edition|omnibus|pack))?|\d+ in \d+|complete " + _SET_NOUN + r"|"
    r"the complete \w+(?: \w+)? " + _SET_NOUN + r"|"
    r"(?:books?|volumes?|vols?|novels?|parts?) \d+ (?:to |and |thru |through |)\d+|"
    r"\d+ \d+ series)\b"
)


def collection_wording(text: str) -> str | None:
    """The collection wording in ``text`` (any form; see ``_COLLECTION``), else None. A
    single book's own label ("Book 4", "Saga 02") is never collection wording."""
    words = " ".join(tokens(text))
    m = _COLLECTION.search(words)
    if not m:
        return None
    found = m.group(0)
    # "4 book" alone right before a number is a label ("Book 4" reversed never happens;
    # "Saga 4 Book 2" does not exist), so a bare count needs a plural or a set word.
    if re.fullmatch(r"\d+ ?(?:book|novel|volume|title|ebook)", found):
        tail = words[m.end() :].split()[:1]
        if not tail or tail[0].isdigit():
            return None
    return found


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
    # T40 (live measure): the author after the title, in any of the author's forms
    # ("Fifty.Shades.of.Grey.EL.James...": initials run together).
    if any(f and run[: len(f)] == f for a in book.authors for f in author_forms(a)):
        return True
    if len(run) == 1 and word in ARTICLES:  # an inverted article: "Dragon Tattoo The" (12-09)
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


_SERIES_NAME_WORDS = {"saga", "series", "cycle", "trilogy", "chronicles", "duology", "quartet",
                      "universe", "sequence"}  # fmt: skip


def _is_number(word: str) -> bool:
    return (word.isdigit() and len(word) <= 3) or word in _NUMBER_WORDS or word in _ROMAN


def _before(norm, offsets, seq, span, book) -> str | None:
    """T37 (general method): in the title's own segment, first remove the known labels
    before the title: author names, the catalog's series names, series numbers and labels,
    formats, edition and retail notes, years. Only a word left over that runs straight into
    the title refuses it ("The Last Magician", "Der Dieb von Krondor"). Words in another
    segment (brackets, " - ", a colon) are ignored.

    T38: a series label is also recognised by the shape of
    the name, with no source naming the series: words that sit between the author and the
    title in one segment ("Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk"),
    or that end in a series word ("... Darkwar Saga Flight of the Nighthawks"), are a label.
    A single leftover word after a separator still refuses ("The Last Magician")."""
    i = span[0] - 1
    if i < 0 or _strong(norm[offsets[i][1] : offsets[span[0]][0]], False):
        return None
    j = i
    while j > 0 and not _strong(norm[offsets[j - 1][1] : offsets[j][0]], False):
        j -= 1
    removed = _labels(seq, j, span[0], book)
    if i in removed:
        return None
    if _shaped_label(seq, j, i, removed, book):
        return None
    return seq[i]


def _shaped_label(seq, start: int, last: int, removed: set[int], book) -> bool:
    """The leftover run ending at ``last`` is a series label by its shape (see ``_before``)."""
    k = last
    while k > start and k - 1 not in removed:
        k -= 1
    run = seq[k : last + 1]
    core = [w for w in run if w not in ARTICLES]
    if not core or core[-1] in _NOT_NAME - ARTICLES:
        return False
    if core[-1] in _SERIES_NAME_WORDS | {"mystery", "mysteries", "novels", "files", "chronicle"}:
        return True
    authors = _author_positions(seq, start, k, book)
    # Between the author and the title in one segment ("Corey The Expanse Leviathan Wakes").
    # Residual risk, accepted: "Feist The Last Magician" written with no separator reads
    # as a label too, unless the catalog knows "The Last Magician" (rule 2a refuses then).
    return bool(authors) and max(authors) == k - 1


def _author_positions(seq, start: int, end: int, book) -> set[int]:
    found: set[int] = set()
    for form in sorted((f for a in book.authors for f in author_forms(a)), key=len, reverse=True):
        for a, b in _spans(seq[start:end], form):
            found |= set(range(start + a, start + b))
    return found


def _labels(seq: list[str], start: int, end: int, book: Book) -> set[int]:
    """Positions in ``seq[start:end]`` that are known labels (see ``_before``)."""
    removed: set[int] = set()
    phrases = [f for a in book.authors for f in author_forms(a)]
    for name in [*(n for n, _ in book.series), *book.known_series, *book.series_positions]:
        t = tokens(name)
        phrases += [t, [w for w in t if w not in ARTICLES]]
    for phrase in sorted((p for p in phrases if p), key=len, reverse=True):
        for a, b in _spans(seq[start:end], phrase):
            removed |= set(range(start + a, start + b))
    for k in range(start, end):
        w = seq[k]
        if (
            _is_number(w)
            or w in _LABEL_WORDS
            or w in _NOISE
            or w in _EDITION
            or w in {"retail", "unabridged", "abridged"}
            or re.fullmatch(r"(19|20)\d\d|\d+(kbps|k)|v\d+", w)
        ):
            removed.add(k)
    # An article belongs to the label after it ("The Riftwar Saga"), never to a leftover.
    for k in sorted(range(start, end), reverse=True):
        if seq[k] in ARTICLES and (k + 1 in removed or k + 1 == end):
            removed.add(k)
    return removed


def _neighbour(raw, seq, span, book, after: bool) -> str | None:
    """T35 (redesign): extra words are ignored unless they show a different
    work. Before the title nothing refuses here (author, series and imprint prefixes); only a
    catalog title ending in this one does (``disqualifier`` rule 2). After the title, inside
    its own segment, an unknown word is the start of an unknown subtitle (12-20 decision)."""
    offsets, norm = _token_offsets(raw)
    if len(offsets) != len(seq):
        return None
    if not after:
        return _before(norm, offsets, seq, span, book)
    i = span[1]
    if not 0 <= i < len(seq):
        return None
    gap = norm[offsets[span[1] - 1][1] : offsets[i][0]]
    if _strong(gap, True):
        return None
    word = seq[i]
    if word in _SERIES_NAME_WORDS:  # the title used as a series name: "Midkemia Saga 1"
        return word
    end = _segment_end(norm, offsets, i)
    if _metadata_run(seq, i, end, book):
        return None
    # T36: a collection request followed by collection words is that collection
    # ("The Serpentwar Saga 4-book Bundle", "... Omnibus", "... Complete Box Set").
    if book.is_collection and all(
        w in _COLLECTION_LABEL or (w.isdigit() and len(w) <= 2) or w in _NUMBER_WORDS
        for w in seq[i:end]
    ):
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
_COLLECTION_LABEL = {
    "book", "books", "bundle", "omnibus", "box", "boxed", "set", "complete",
    "collection", "edition", "volume", "volumes", "series", "the", "ebook",
}  # fmt: skip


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


def _folded(text: str) -> str:
    """``tokens``' folding, keeping the separators."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"['\u2019`]", "", text)


def _label_join(raw: str, core: list[str], seq: list[str], span: tuple[int, int]) -> bool:
    """The series name runs straight into the title (space, dash, dot, colon), not a list
    joined by a comma, "&", "+" or "and" (a list of books is a collection)."""
    words = r"\W+".join(re.escape(w) for w in core)
    first = re.escape(seq[span[0]]) if span[0] < len(seq) else ""
    return bool(first) and bool(
        re.search(rf"\b{words}[\s._:\-\u2013\u2014]+{first}\b", _folded(raw))
    )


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
    found = {n for _, n in _labelled_numbers(seq, [name for name, _ in book.series])}
    for m in re.finditer(r"\[(\d{1,2}(?:\.\d{1,2})?)\]", raw):
        found.add(_num(m.group(1)))
    return found


def series_number_mismatch(raw: str, seq: list[str], book: Book, span=None) -> str | None:
    """The reason when every number the name attaches to one of the book's series differs
    from the book's position in that same series, else None."""
    positions = {_key(n): _num(p) for n, p in book.series if p}
    if not positions:
        return None
    hits, misses = 0, []
    for name, number in _labelled_numbers(seq, [n for n, _ in book.series], span):
        want = positions.get(_key(name))
        if want is None:
            continue
        if number == want:
            hits += 1
        else:
            misses.append(f"series number {number} of {name}, not {want}")
    if len(positions) == 1:  # a bare index ("[01.00]") can only mean the one series
        (want,) = positions.values()
        for m in re.finditer(r"\[(\d{1,2}(?:\.\d{1,2})?)\]", raw):
            if _num(m.group(1)) == want:
                hits += 1
            else:
                misses.append(f"series number {_num(m.group(1))}, not {want}")
    return misses[0] if misses and not hits else None


def _labelled_numbers(seq: list[str], names, inside=None) -> list[tuple[str, str]]:
    """(series name, book number) for every series name in the name followed (or preceded)
    by a book number. T40 (live measure): a series name inside the matched title (``inside``,
    "Defiance of the Fall 15" is the title) is the title, not a label."""
    found = []
    for name in names:
        s = tokens(name)
        s = s[1:] if s and s[0] in ARTICLES else s
        for i, j in _spans(seq, s):
            if inside and inside[0] <= i and j <= inside[1]:
                continue
            nxt = seq[j : j + 2]
            after = seq[j + 1 : j + 3]
            if after and (
                after[0] in _COUNT_WORDS - {"book", "volume"}
                or (
                    after[0] in {"book", "volume"}
                    and after[1:2]
                    and not after[1].isdigit()
                    and after[1] not in _NUMBER_WORDS
                )
            ):
                continue  # "Serpentwar Saga 4-book Bundle", "Saga 3 novels": a count
            if nxt and nxt[0] in {"book", "bk", "vol", "volume", "no", "number"}:
                nxt = nxt[1:]
            if len(nxt) >= 2 and nxt[0].isdigit() and nxt[1].isdigit():
                continue  # T40: "Darkwar Saga 01-03" is a range, not book 1
            if nxt and (
                (nxt[0].isdigit() and len(nxt[0]) <= 3)
                or nxt[0] in _NUMBER_WORDS
                or nxt[0] in _ROMAN
            ):  # a year ("Dune (2014)") is not a book number
                found.append((name, _num(nxt[0])))
            elif (
                i >= 3
                and seq[i - 1] == "of"
                and seq[i - 3] in {"book", "bk", "vol", "volume", "no", "number"}
                and (seq[i - 2].isdigit() or seq[i - 2] in _NUMBER_WORDS)
            ):  # "Book 2 of Name"
                found.append((name, _num(seq[i - 2])))
            # T39: a number BEFORE the series name is a reading-order or
            # list prefix ("[07 Conclave of Shadows 02]", "20. Conclave of Shadows 02"), never
            # the series number: only the number attached after the name counts.
    return found


# T39: a reading-order or list prefix: a number that opens the name or a bracket
# ("008 And Then There Were None", "[07 Name 02]") or is written as a list item ("20. Name").
_PREFIX = re.compile(
    r"(?:^|[\[(])\s*(\d{1,3})(?=[\s._-]+[A-Za-z])"  # opens the name or a bracket
    r"|(?<![\d.])(\d{1,3})\.(?=\s+[A-Za-z])"  # a list item: "20. Name"
)


def prefix_numbers(raw: str) -> set[str]:
    """Values written as reading-order or list prefixes in the raw name."""
    return {_num(a or b) for a, b in _PREFIX.findall(raw)}


def series_evidence(text: str, book: Book) -> int:
    """T37: the removed labels still count when choosing among accepted releases:
    2 = the book's series name with its own number, 1 = the series name, else 0."""
    seq = tokens(text)
    names = [n for n, _ in book.series]
    wanted = {_num(p) for _, p in book.series if p}
    if any(n in wanted for _, n in _labelled_numbers(seq, names)):
        return 2
    plain = [[w for w in tokens(n) if w not in ARTICLES] for n in names]
    return 1 if any(p and _spans(seq, p) for p in plain) else 0


def _key(name: str) -> str:
    return " ".join(w for w in tokens(name) if w not in ARTICLES)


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
    # T40 (live measure): a sibling title inside one of the book's series names ("Hannibal"
    # in "Hannibal Lecter 2") is part of that series name, not another book.
    series_spans = [
        sp
        for n in {*(n for n, _ in book.series), *book.known_series}
        for sp in _spans(seq, _core(tokens(n)))
    ]
    for sibling in book.siblings:
        s = tokens(sibling)
        if len(s) >= 2 or (s and len(s[0]) > 3):
            core = s[1:] if s and s[0] in ARTICLES else s
            if _find(tokens(book.title), core) >= 0:
                continue
            for i, j in _spans(seq, core):
                inside = span[0] <= i < span[1] or span[0] < j <= span[1]
                if inside or any(a <= i and j <= b and (b - a) > (j - i) for a, b in series_spans):
                    continue
                if seq[j : j + 1] and seq[j] in _SERIES_WORDS - {
                    "book",
                    "bk",
                    "vol",
                    "volume",
                    "no",
                }:
                    continue  # part of a series name: "Red Rising Saga 2 - Golden Son"
                # T40: "Throne of Glass Heir of Fire": the known series, then the title.
                if j == span[0] and _is_series(sibling, book) and _label_join(raw, core, seq, span):
                    continue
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
            if COLLECTION_TITLE.search(sibling):  # T40: say what it is
                return f"a collection: the catalog's separate record {sibling!r}"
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
    # T40: a matching series number never overrides a title that
    # runs on into other words ("[Riftwar Legacy 01] - Krondor-The Betrayal" is not
    # "Krondor: Tear of the Gods", whatever its number says).
    if word := _neighbour(raw, seq, span, book, after=True):
        return f"the title continues ({word!r}...)"
    if word := _neighbour(raw, seq, span, book, after=False):
        return f"the title is the end of a longer one (...{word!r})"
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
    # T40 (test.39 item 1d): a number is compared only with the position in the
    # series the release names; a cycle number (Riftwar Cycle 13) is never compared with a
    # sub-series number (Riftwar Legacy 03).
    if mismatch := series_number_mismatch(raw, seq, book, span):
        return mismatch
    # T37: the number is another catalog book's place in a series the name gives
    # ("Conclave of Shadows - 1 - King of Foxes": book 1 is Talon of the Silver Hawk).
    own = {(_key(n), _num(p)) for n, p in book.series if p}
    places = {
        _key(n): {_num(p): t for p, t in ps.items()} for n, ps in book.series_positions.items()
    }
    names = {n for n, _ in book.series} | set(book.known_series) | set(book.series_positions)
    for name, number in _labelled_numbers(seq, sorted(names), span):
        other = places.get(_key(name), {}).get(number)
        if other and (_key(name), number) not in own and tokens(other) != tokens(book.title):
            return f"series number {number} of {name} is {other}"
    # 4. a range or a collection, unless the request is the collection.
    if not book.is_collection:
        if (found := collection_wording(text)) and not collection_wording(book.title):
            return f"a collection ({found})"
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
    # 7. another language. A foreign-language marker in the name always refuses: a foreign
    # edition is not evidence for this book (restored T36). ``languages=False``
    # only leaves the structured language field to the release profile.
    wanted_lang = lang_code(book.language) or "en"
    if languages and (have := lang_code(cand_language)) and have != wanted_lang:
        return f"another language ({have})"
    # T39 (measure: "Tana French - In the Woods"): a word of the book's own author name
    # ("French", "English", "Welsh") is the author, not a language marker.
    named = set()
    for author in book.authors:
        for form in author_forms(author):
            for i, j in _spans(seq, form):
                named.update(range(i, j))
    langs = {
        _LANG[w]
        for k, w in enumerate(seq)
        if w in _LANG and not span[0] <= k < span[1] and k not in named
    }
    title_words = set(tokens(book.title))
    for lang, words in _FUNCTION_WORDS.items():
        if len({w for w in outside if w in words and w not in title_words}) >= 2:
            langs.add(lang)
    if langs and wanted_lang not in langs:
        return f"another language ({', '.join(sorted(langs))})"
    return None


# --- the one entry point -------------------------------------------------------------------


def match(cand: Candidate, book: Book, *, languages: bool = True) -> Verdict:
    """``languages=False`` leaves the structured language field to a separate requirement
    (BiblioHound's release profile checks it); language markers in the name still refuse."""
    seq = tokens(cand.text)
    identified = bool(cand.identifiers & book.identifiers)
    span, hits = None, []
    for form in title_forms(book):
        hits = _spans(seq, form)
        if hits:
            span = hits[0]
            break
    found = credited(book, cand, seq, identified)
    if span is None and not identified:
        # T38 (item 5): the authors found are kept, so the replay shows what was read.
        return Verdict(False, "title not found", None, found)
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
            verdict = Verdict(True, "title and author", place, found, identified)
            verdict.unconfirmed = unconfirmed_number(cand.text, seq, place, book)
            return verdict
        problem = problem or why
    return Verdict(False, problem, span, found, identified)


_PART_SPLIT = re.compile(r"[\[\](){}|]|\s[-\u2013\u2014]+\s|\s+by\s+", re.I)


def read_parts(text: str, book: Book) -> dict:
    """T38: how a name reads, part by part, for the replay: the
    catalog authors found, the series labels, and the part left as the name's title."""
    seq = tokens(text)
    authors = credited(book, Candidate(text), seq, False)
    forms = [f for a in book.authors for f in author_forms(a)]
    labels, rest = [], []
    for part in _PART_SPLIT.split(text or ""):
        words = tokens(part)
        if not words:
            continue
        for form in sorted(forms, key=len, reverse=True):
            for a, b in reversed(_spans(words, form)):
                words = words[:a] + words[b:]
        words = [w for w in words if w not in _NOISE and _word_is_book(w)]
        if not words:
            continue
        if any(_is_number(w) for w in words) and len(words) <= 6 and words[-1].isdigit():
            labels.append(" ".join(words))
        elif words:
            rest.append(" ".join(words))
    title = max(rest, key=len, default="")
    return {
        "authors": authors,
        "labels": labels,
        "title": title,
        "other": [r for r in rest if r != title],
    }


def _word_is_book(word: str) -> bool:
    return not re.fullmatch(r"(19|20)\d\d|\d+(kbps|k)|v\d+|epub|mobi|azw3?|pdf|m4b|mp3", word)


_COUNT_WORDS = {"book", "books", "volume", "volumes", "novel", "novels", "novellas", "story",
                "stories", "title", "titles", "ebooks", "in", "kbps", "kb", "k", "khz", "mb",
                "gb", "min", "mins", "hrs", "h", "x", "pages", "p"}  # fmt: skip


def stated_numbers(
    raw: str, seq: list[str], span: tuple[int, int], book: Book
) -> list[tuple[str | None, str]]:
    """T38 (item 2b/2c): (series name or None, number) for every book number the name states
    outside the title, whether or not any source names the series: "Series - 1 - Title",
    "[Bobiverse 04]", "Series 02 Title", "(Saga, Book 3)", "[01.00]". Years, versions,
    bitrates, counts ("4-book", "3 volume set"), ranges and parts are not book numbers."""
    names = sorted(
        {n for n, _ in book.series} | set(book.known_series) | set(book.series_positions)
    )
    out = [(n, num) for n, num in _labelled_numbers(seq, names, span)]
    named = {num for _, num in out}
    prefixes = prefix_numbers(raw) - named
    ranged = {int(x) for m in _RANGE.finditer(raw) for x in m.groups()}
    for k, w in enumerate(seq):
        if span[0] <= k < span[1] or not (w.isdigit() and len(w) <= 3):
            continue
        nxt, prev = seq[k + 1 : k + 2], seq[k - 1 : k]
        if nxt and nxt[0] in _COUNT_WORDS - {"book", "volume"}:
            continue  # "4 books", "3 novels": a count
        if (
            nxt
            and nxt[0] in {"book", "volume"}
            and seq[k + 2 : k + 3]
            and seq[k + 2]
            in {"bundle", "set", "box", "boxed", "collection", "omnibus", "series", "edition"}
        ):
            continue  # "4 book bundle"
        if prev and prev[0] in {"part", "pt", "of", "v", "disc", "cd", "disk", "track"}:
            continue
        if nxt and nxt[0] == "of":
            continue  # "1 of 3": a part
        if int(w) in ranged or int(w) == 0:
            continue
        if _num(w) in named or _num(w) in prefixes:
            continue  # T39: a reading-order or list prefix is not a book number
        out.append((None, _num(w)))
    for m in re.finditer(r"\[(\d{1,2})\.(\d{1,2})\]", raw):
        value = _num(f"{m.group(1)}.{m.group(2)}")
        if value not in {num for _, num in out}:
            out.append((None, value))
    return out


def unconfirmed_number(raw: str, seq: list[str], span: tuple[int, int], book: Book) -> str | None:
    """The plain reason when the name states a book number and no source gives this book's
    place in a series (the number could be any book of it), else None."""
    if any(p for _, p in book.series):
        return None  # a known place: rule 3 already checks the number against it
    stated = stated_numbers(raw, seq, span, book)
    if not stated:
        return None
    name, number = next(((n, v) for n, v in stated if n), stated[0])
    where = f" of {name}" if name else ""
    return (
        f"the release calls it book {number}{where}, and no book list gives this book's "
        "place in a series, so the number cannot be confirmed"
    )
