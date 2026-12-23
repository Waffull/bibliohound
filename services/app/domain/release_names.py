"""Read an indexer release name into author, title and labels (T24-1, T25-3; 2026-12-19).

T25-3: one parser. Every token is classified first (format, year, version, "Retail" and
other file words, release group, series tag, label, author, title), then the author and
title are read from what is left, and the reason names what is actually missing.

Indexer names have no structured author. Earlier rules accepted only a few exact layouts,
so the commonest names here were never confirmed:

    Raymond E Feist - [Riftwar] - Midkemia- The Chronicles of Pug - Stephen Abrams (v5.0) (epub)
    Midkemia: The Cronicles of Pug (Riftwar) by Raymond E. Feist 2013 [EPUB] [Retail]
    Dennis E Taylor - [Bobiverse 04] - Heaven's River (epub)
    Feist, Raymond E. - Chaoswar 02 A Crown Imperilled

A name confirms the book only when every part of it is accounted for:

- an author part is a catalog author, written in any order, with or without initials,
  dots or underscores ("Feist, Raymond E.", "Raymond E Feist"); a surname alone never is;
- exactly one title part is the catalog title, optionally after a series prefix that ends
  in a number ("Chaoswar 02 A Crown Imperilled");
- a part right after the title may be its subtitle ("Midkemia- The Chronicles of Pug"),
  under the item 11 rules (no content words such as "Summary", no volume numbers);
- bracketed or parenthesized parts are labels: formats, years, versions, "Retail" are
  ignored; a series tag is ignored when it agrees with the saved series and position, or,
  with no saved series, when it names a series ("[Riftwar]", "[Chaoswar Saga 02]");
  a range ("Books 1-4"), a part or content words are never ignored, except the omnibus's
  own label when the requested book is that omnibus.

Anything else (another title, an unknown person, a "Part 1 of 3") leaves it unconfirmed.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from types import SimpleNamespace

from app.domain.series_identity import (
    _BARE_SERIES_PART,
    _CONTENT_PART,
    _LABEL_WORDS,
    extra_part_allowed,
    series_note_agrees,
)
from app.domain.title_matching import collection_title_agrees, compatible_title

_EXTENSION = re.compile(r"\.(?:epub|mobi|azw3?|pdf|m4b|mp3|flac|cbz|zip|rar)$", re.I)
_BRACKET = re.compile(r"\[([^\[\]]*)\]|\(([^()]*)\)|\{([^{}]*)\}")
# A whole label made only of these words is about the file, not the book.
_FILE_WORDS = re.compile(
    r"^(?:epub|mobi|azw3?|pdf|m4b|mp3|flac|aac|retail|ebook|e|book|audiobook|audio|"
    r"unabridged|english|eng|en|us|uk|kindle|digital|edition|ed|version|"
    r"(?:19|20)\d\d|true|scan|ocr|calibre|kf8|web|dl|webdl)$"
)
_SEPARATOR = re.compile(r"\s*\|\s*|\s+[-–—]+\s+|(?<=\w)[-–—]+\s+|\s+[-–—]+(?=\w)|\s+by\s+", re.I)
_RANGE = re.compile(r"\d\s*[-–]\s*\d")
_SERIES_PREFIX = re.compile(
    r"^(?P<prefix>.*?[^\W\d_].*?)[\s.,#]+(?P<number>\d{1,3}(?:\.\d)?)\s+(?P<rest>.+)$"
)


def words(text: str) -> list[str]:
    """Words of a name, ignoring case, punctuation, dots and underscores."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"['\u2019]", "", text)
    return re.sub(r"[\W_]+", " ", text).split()


def author_forms(author: str, *, inverted: bool = True) -> list[list[str]]:
    """Ways a name writes one person: with or without initials, and surname first only
    when ``inverted`` (the text has the comma: "Feist, Raymond E.", never "Feist Raymond")."""
    full = words(author)
    core = [word for word in full if len(word) > 1]
    forms = []
    for value in (full, core):
        if len(value) < 2:
            continue
        forms.append(value)
        if inverted:
            for split in range(1, len(value)):
                forms.append(value[split:] + value[:split])
    return forms or ([full] if full else [])


_FORMATS = {
    "epub", "mobi", "azw", "azw3", "pdf", "m4b", "mp3", "flac", "aac", "ogg", "opus", "cbz",
    "cbr", "kf8", "lit", "fb2", "djvu", "txt", "rtf", "docx",
}  # fmt: skip
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_VERSION = re.compile(r"^v\d+(?:\.\d+)*$", re.I)


_LANGUAGES = {
    "german", "deutsch", "english", "french", "francais", "français", "spanish", "espanol",
    "español", "italian", "italiano", "dutch", "nederlands", "polish", "russian",
}  # fmt: skip
_AUDIO_WORDS = {"hoerbuch", "hörbuch", "ungekuerzt", "ungekürzt", "abook", "audiobook"}


def _word_kind(word: str) -> str | None:
    """What a single word says about the file, or None when it may be part of the book."""
    if word in _LANGUAGES:
        return "language"  # the language check decides; it never names another book
    if word in _AUDIO_WORDS:
        return "file"
    if word in _FORMATS:
        return "format"
    if _YEAR.match(word):
        return "year"
    if _VERSION.match(word):
        return "version"
    if _FILE_WORDS.match(word):
        return "file"
    return None


def _file_label(text: str) -> bool:
    """Formats, years, versions, "Retail": about the file, not the book."""
    if re.fullmatch(r"\s*v\d+(?:\.\d+)*\s*", text, re.I):
        return True
    found = words(text)
    return bool(found) and all(_FILE_WORDS.match(word) or _word_kind(word) for word in found)


def _plain_words(text: str) -> list[str]:
    """Words keeping version dots ("v5.0") so a version is one token."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"['\u2019]", "", text)
    return [w.strip(".") for w in re.split(r"[^\w.]+|_", text) if w.strip(".")]


def _peel(text: str):
    """Split file words off both ends of a part: ("Raymond E. Feist", [("year", "2013")])."""
    tokens = re.findall(r"\S+", text)
    peeled = []

    def kind(token):
        if re.search(r"[()\[\]{}]", token):
            return None  # a broken bracket ("(m4b]") is never a clean label
        plain = _plain_words(token)
        return _word_kind(plain[0]) if len(plain) == 1 else None

    while tokens and (found := kind(tokens[-1])):
        peeled.insert(0, (found, tokens.pop()))
    while tokens and (found := kind(tokens[0])) and found != "year":
        # A leading year can start a title ("1984"); only trailing ones are peeled.
        peeled.append((found, tokens.pop(0)))
    return " ".join(tokens).strip(" .,;:-–—"), peeled


def _same_name(found: list[str], author: str, inverted: bool) -> bool:
    if not found:
        return False
    core = [word for word in found if len(word) > 1]
    return any(
        found == form or (len(core) >= 2 and core == form)
        for form in author_forms(author, inverted=inverted)
    )


def _author_of(text: str, authors: list[str]) -> str | None:
    found = words(_peel(text)[0])
    for author in authors:
        if _same_name(found, author, "," in text):
            return author
    return None


@dataclass
class Token:
    kind: str  # format, year, version, language, file, group, series, label, author, title,
    # subtitle, refused (a label that names something else), refused-title (the title
    # with a subtitle that names other work) or unknown
    text: str
    note: str = ""


@dataclass
class Reading:
    authors: list[str] = field(default_factory=list)
    author_text: list[str] = field(default_factory=list)
    title_text: str | None = None
    labels: list[str] = field(default_factory=list)
    why: str = ""
    years: list[int] = field(default_factory=list)
    formats: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    group: str | None = None
    tokens: list[Token] = field(default_factory=list)

    @property
    def confirmed(self) -> bool:
        return bool(self.authors and self.title_text and not self.why)

    @property
    def outcome(self) -> str:
        """For the replay census: clean, title missing, author missing or refused."""
        if self.confirmed:
            return "clean"
        if not self.title_text:
            return "title not found"
        if not self.authors:
            return "author not found"
        return "refused"

    def summary(self) -> str:
        return " ".join(f"{t.kind}:{t.text!r}" for t in self.tokens)


def _omnibus_label(label: str, title: str) -> bool:
    """'(The Serpentwar Saga, Books 1-4)' on the requested omnibus 'The Serpentwar Saga'."""
    bare = re.sub(
        r"[\s,:]*(?:books?|bks?|vols?\.?|volumes?|#)?\s*\d+\s*[-–]\s*\d+\s*$", "", label, flags=re.I
    )
    return bool(bare.strip()) and words(bare) == words(title)


def _series_shape(text: str) -> str | None:
    """'10 Chaoswar Saga 02' -> 'Chaoswar Saga 02': a series name with its position; a
    leading cycle number (Feist's Riftwar cycle) is set aside."""
    text = re.sub(r"[,#]", " ", text).strip()
    text = re.sub(r"^\d{1,3}(?:\.\d)?\s+(?=[^\W\d_])", "", text)
    return text if _BARE_SERIES_PART.match(text) else None


def label_why(label: str, work) -> str | None:
    """None when a bracketed label does not change which book this is, else why it does."""
    series = [entry for entry in work.get("series") or [] if isinstance(entry, dict)]
    text = label.strip()
    if not text or _file_label(text):
        return None
    if _omnibus_label(text, work["title"]):
        return None
    if _RANGE.search(text):
        return "a range of books"
    if _CONTENT_PART.search(text.casefold()):
        return "a part or different content"
    shaped = _series_shape(text)
    if series:
        if series_note_agrees(
            shaped or text, series, require_position=bool(re.search(r"\d", text))
        ):
            return None
        saved = ", ".join(
            f"{entry.get('name')} {entry.get('position') or ''}".strip() for entry in series
        )
        return f"another series or position than the saved {saved}"
    if shaped:
        name = _BARE_SERIES_PART.match(shaped)["name"]
        if _LABEL_WORDS.sub(" ", name.casefold()).strip():
            return None
        return "not a series name"
    return None if extra_part_allowed(text, []) else "different content"


def label_allowed(label: str, work) -> bool:
    """A bracketed label that does not change which book this is."""
    return label_why(label, work) is None


def _title_part(part: str, work) -> tuple[str | None, str | None]:
    """(title, subtitle) when this part is the catalog title, else (None, None)."""
    title = work["title"]
    if compatible_title(part, title) or collection_title_agrees(part, title):
        return part, None
    prefix = _SERIES_PREFIX.match(part)
    if prefix and compatible_title(prefix["rest"], title):
        label = f"{prefix['prefix']} {prefix['number']}"
        if label_allowed(label, work):
            return prefix["rest"], None
    head, colon, tail = part.partition(":")
    if colon and compatible_title(head, title) and tail.strip() and own_subtitle(work):
        return head, tail.strip()
    return None, None


def own_subtitle(work) -> bool:
    """A release may add a subtitle only when the catalog title has none of its own:
    "Atmosphere: Another Story" is not "Atmosphere: A Love Story"."""
    return ":" not in (work.get("title") or "")


_GROUP = re.compile(r"(?<=[\)\]\w])-(?P<group>[A-Za-z0-9]{2,24})$")


def _segments(name: str):
    """(text, bracketed) parts in order, plus a trailing release group."""
    text = _EXTENSION.sub("", " ".join(unicodedata.normalize("NFKC", name or "").split()))
    if " " not in text and text.count(".") >= 2:
        text = re.sub(r"(?<!\bv\d)[._]", " ", text)  # scene names: Author.Title.2013.EPUB
        scene = True
    else:
        scene = False
    text = text.replace("_", " ")
    group = None
    found = _GROUP.search(text)
    if found:
        before = text[: found.start()]
        last = _plain_words(before.split()[-1]) if before.split() else []
        if before.endswith((")", "]")) or (last and _word_kind(last[-1])):
            group, text = found["group"], before
    if scene:
        text = text.replace("-", " - ")
    parts = []
    position = 0
    for match in _BRACKET.finditer(text):
        parts.extend((p, False) for p in _SEPARATOR.split(text[position : match.start()]))
        parts.append((next(g for g in match.groups() if g is not None), True))
        position = match.end()
    parts.extend((p, False) for p in _SEPARATOR.split(text[position:]))
    parts = [
        (re.sub(r"^by\s+", "", p.strip(" .,;:-–—"), flags=re.I), b)
        for p, b in parts
        if p and p.strip(" .,;:-–—")
    ]
    return parts, group


def tokens(name: str, work) -> tuple[list[Token], str | None]:
    """Classify every part of a release name against one catalog book."""
    authors = [a for a in work.get("authors") or [] if a and a.strip()]
    parts, group = _segments(name)
    found: list[Token] = []
    title_at = None
    for part, bracketed in parts:
        text, peeled = _peel(part)
        after = [Token(kind, value) for kind, value in peeled]
        if not text:
            pass
        elif _file_label(text):
            found.append(Token("file", text))
        elif (author := _author_of(text, authors)) is not None:
            found.append(Token("author", text, author))
        elif bracketed:
            why = label_why(text, work)
            if why is None:
                kind = "series" if _series_shape(text) else "label"
                found.append(Token(kind, text))
            else:
                found.append(Token("refused", text, why))
        elif title_at is None and (hit := _title_part(text, work))[0]:
            title, subtitle = hit
            if subtitle and not extra_part_allowed(subtitle, work.get("series") or []):
                found.append(Token("refused-title", text, subtitle))
            else:
                title_at = len(found)
                found.append(Token("title", text))
        elif (
            title_at is not None
            and title_at == len(found) - 1
            and own_subtitle(work)
            and extra_part_allowed(text, work.get("series") or [])
        ):
            # "Midkemia- The Chronicles of Pug": a subtitle right after the title.
            found.append(Token("subtitle", text))
        elif (shaped := _series_shape(text)) and label_why(text, work) is None:
            found.append(Token("series", shaped))
        else:
            found.append(Token("unknown", text))
        found.extend(after)
    if group:
        found.append(Token("group", group))
    return found, group


def read_name(name: str, work) -> Reading:
    reading = Reading()
    if not [a for a in work.get("authors") or [] if a and a.strip()] or not work.get("title"):
        reading.why = "the catalog has no title or author to compare"
        return reading
    found, reading.group = tokens(name, work)
    reading.tokens = found
    for token in found:
        if token.kind == "author":
            reading.authors.append(token.note)
            reading.author_text.append(token.text)
        elif token.kind == "title":
            reading.title_text = token.text
        elif token.kind == "year":
            reading.years.append(int(token.text))
        elif token.kind == "format":
            reading.formats.append(_plain_words(token.text)[0])
        elif token.kind == "language":
            reading.languages.append(_plain_words(token.text)[0])
        elif token.kind in {"series", "label", "subtitle"}:
            reading.labels.append(token.text)
    reading.authors = list(dict.fromkeys(reading.authors))
    unknown = [t.text for t in found if t.kind == "unknown"]
    refused = [t for t in found if t.kind == "refused"]
    problems = []
    retitled = [t for t in found if t.kind == "refused-title"]
    if retitled:
        problems.append(
            f"title not found: {retitled[0].text!r} adds the subtitle {retitled[0].note!r}, "
            "which names a different work"
        )
    elif not reading.title_text:
        wanted = set(words(work["title"]))
        guess = max(
            unknown,
            key=lambda text: (len(wanted & set(words(text))), len(words(text))),
            default=None,
        )
        problems.append(
            "title not found: "
            + (f"the name's title reads {guess!r}" if guess else "no title in the name")
            + f", not {work['title']!r}"
        )
        unknown = [text for text in unknown if text != guess]
    problems.extend(f"the label {t.text!r} is {t.note}" for t in refused)
    if not reading.authors:
        # A trailing "subtitle" may be the credit of someone else ("Title - Stephen King").
        subtitles = [t.text for t in found if t.kind == "subtitle"]
        others = [text for text in unknown + subtitles if len(words(text)) <= 4]
        problems.append(
            "author not found: "
            + (f"the name credits {others[0]!r}" if others else "no author in the name")
            + f", not {' or '.join(work['authors'])}"
        )
        unknown = [text for text in unknown if not others or text != others[0]]
    problems.extend(
        f"{text!r} is neither the catalog title nor a catalog author" for text in unknown
    )
    reading.why = "; ".join(problems)
    return reading


def closeness(name: str, work) -> tuple[int, int]:
    """For the replay: names with the author and most title words first."""
    found = set(words(name))
    title = set(words(work.get("title") or ""))
    author = any(
        all(word in found for word in form)
        for value in work.get("authors") or []
        for form in author_forms(value)
    )
    return (-int(author), -len(title & found))


def title_confirmed(title: str, work) -> bool:
    """A source title with labels and an optional subtitle, for sources that credit the
    author separately (MAM): "A Crown Imperilled (Chaoswar Saga 02)" with no saved series."""
    labels = [next(g for g in m.groups() if g is not None) for m in _BRACKET.finditer(title)]
    if not all(label_allowed(label, work) for label in labels):
        return False
    parts = [p.strip(" .,;:-–—") for p in _SEPARATOR.split(_BRACKET.sub(" | ", title))]
    parts = [p for p in parts if p and not _file_label(p)]
    if not parts:
        return False
    found, subtitle = _title_part(parts[0], work)
    series = work.get("series") or []
    if not found or (subtitle and not extra_part_allowed(subtitle, series)):
        return False
    if len(parts) == 1:
        return True
    return len(parts) == 2 and own_subtitle(work) and extra_part_allowed(parts[1], series)


def whole_omnibus(name: str, work) -> bool:
    """The requested book is this omnibus: 'The Serpentwar Saga (The Serpentwar Saga,
    Books 1-4)' for 'The Serpentwar Saga' (T24-3). Its own range label is not a pack."""
    labels = [next(g for g in m.groups() if g is not None) for m in _BRACKET.finditer(name)]
    if not any(_omnibus_label(label, work["title"]) for label in labels):
        return False
    rest = _BRACKET.sub(" | ", _EXTENSION.sub("", name))
    parts = [p.strip(" .,;:-–—") for p in _SEPARATOR.split(rest)]
    return any(p and words(p) == words(work["title"]) for p in parts)


def _baseline_outcome(baseline, name, authors, book):
    """T35: the same name through an earlier build's matcher module (same fields)."""
    from dataclasses import fields

    # Only the fields that build's Book has (T38: test.37 added series_positions, and the
    # resulting TypeError silently dropped the whole baseline re-run).
    known = {f.name for f in fields(baseline.Book)}
    old_book = baseline.Book(
        **{f.name: getattr(book, f.name) for f in fields(book) if f.name in known}
    )
    verdict = baseline.match(baseline.Candidate(name, authors=authors), old_book, languages=False)
    return verdict


def _outcome(verdict):
    return (
        "accept" if verdict.accepted else "reject: " + verdict.reason.split(":")[0].split(" (")[0]
    )


def census(pairs, *, samples=20, seed=26, baseline=None):
    """T25-3: read every (release name, catalog book, source) and count the outcomes,
    with ``samples`` seeded-random examples of each. For the read-only replay."""
    import random

    seen, by_outcome, by_source = set(), {}, {}
    by_baseline, changed = {}, []
    for name, work, source, *credits in pairs:
        authors = [a for a in (credits[0] if credits else None) or [] if a]
        key = (name, work.get("title"), tuple(work.get("authors") or []))
        if not name or not work.get("title") or key in seen:
            continue
        seen.add(key)
        # T33: the census reads names with the evidence-first matcher this build uses.
        from app.domain import book_match as bm
        from app.domain.book_identity import book_for

        verdict = bm.match(bm.Candidate(name, authors=authors), book_for(work), languages=False)
        outcome = _outcome(verdict)
        if baseline is not None:
            # (matcher module, work dict with that build's catalog context)
            module, old_work = baseline(work)
            before = _baseline_outcome(module, name, authors, book_for(old_work))
            by_baseline[_outcome(before)] = by_baseline.get(_outcome(before), 0) + 1
            if _outcome(before) != outcome:
                changed.append(
                    {
                        "name": name,
                        "book": work.get("title"),
                        "before": _outcome(before),
                        "after": outcome,
                        "why": getattr(verdict, "unconfirmed", None) or verdict.reason or "",
                        "why_before": before.reason or "",
                    }
                )
        reading = SimpleNamespace(why=verdict.reason, summary=lambda: [], years=[])
        by_outcome.setdefault(outcome, []).append((name, work, source, reading))
        counts = by_source.setdefault(source or "unknown", {})
        counts[outcome] = counts.get(outcome, 0) + 1
    chooser = random.Random(seed)
    return {
        "total": len(seen),
        "counts": {outcome: len(rows) for outcome, rows in sorted(by_outcome.items())},
        "by_source": by_source,
        "baseline": dict(sorted(by_baseline.items())),
        "changed": sorted(changed, key=lambda row: (row["book"] or "", row["name"])),
        "samples": {
            outcome: [
                {
                    "name": name,
                    "book": work.get("title"),
                    "authors": list(work.get("authors") or []),
                    "source": source,
                    "why": reading.why,
                    "tokens": reading.summary(),
                    "years": reading.years,
                }
                for name, work, source, reading in chooser.sample(rows, min(samples, len(rows)))
            ]
            for outcome, rows in sorted(by_outcome.items())
        },
    }
