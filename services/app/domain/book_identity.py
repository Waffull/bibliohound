"""Adapters from BiblioHound's records to the evidence-first matcher (book_match).

The matcher answers "is this the requested book?" for a release name, a downloaded file's
tags and a library item. This module builds its inputs: the catalog side (title, authors,
series, ISBNs, language, same-language edition titles, other catalog titles by the same
authors, known series names) and the candidate side (text, structured credits, ISBNs,
structured language).
"""

from __future__ import annotations

import re

from sqlalchemy import or_, select

from app.domain import book_match as bm
from app.domain.catalog_titles import optional_subtitle_base

_MAX_SIBLINGS = 400


def _identifiers(values) -> set[str]:
    from app.domain.release_profiles import identifier_values

    found: set[str] = set()
    for value in values or []:
        found |= {str(v).upper() for v in identifier_values(value)}
    return found


_IN_BRACKETS = re.compile(
    r"^(?P<title>.+?)\s*[(\[]\s*(?P<series>[^()\[\]]*?[^\W\d_][^()\[\]]*?)\s*[,;:]?\s*"
    r"(?:#|book\s+|bk\.?\s*|vol\.?\s*|volume\s+|no\.?\s*|nr\.?\s*)(?P<number>\d{1,3}(?:\.\d)?)\s*[)\]]\s*$",
    re.I,
)
_LEADING = re.compile(
    r"^(?P<series>[^:#()\[\]]*?[^\W\d_][^:#()\[\]]*?)\s*,?\s*(?:#|book\s+|vol\.?\s*|volume\s+)"
    r"(?P<number>\d{1,3}(?:\.\d)?)\s*[:\-\u2013]\s+(?P<title>.+)$",
    re.I,
)


def series_in_title(title: str) -> tuple[str, str, str] | None:
    """T38: (series, position, plain title) when a catalog title
    carries its series: "King of Foxes (Conclave of Shadows, #2)", "Heaven's River
    (Bobiverse, Book 4)", "Conclave of Shadows 2: King of Foxes". Another source of series
    facts for books whose catalog record has none."""
    for pattern in (_IN_BRACKETS, _LEADING):
        m = pattern.match((title or "").strip())
        if m and len(bm.tokens(m.group("series"))) >= 1 and bm.tokens(m.group("title")):
            series = m.group("series").strip(" ,;:-")
            label_only = set(bm.tokens(series)) <= bm._LABEL_WORDS | bm.ARTICLES
            if series and not label_only and not bm.COLLECTION_TITLE.fullmatch(series):
                return (
                    series,
                    str(float(m.group("number"))).rstrip("0").rstrip("."),
                    m.group("title").strip(),
                )
    return None


def _series(work: dict, context: dict) -> list[tuple[str, str | None]]:
    saved = [
        (s["name"], str(s["position"]) if s.get("position") is not None else None)
        for s in work.get("series") or []
        if isinstance(s, dict) and s.get("name")
    ]
    known = [(n, p) for n, p in context.get("series") or []]
    if not saved:
        return known

    # T36: a saved series without a position takes it from the catalog's other records
    # (series memberships, provider data), so a contradicting book number still refuses.
    def key(name):
        return " ".join(w for w in bm.tokens(name) if w not in bm.ARTICLES)

    positions = {key(n): p for n, p in known if p}
    filled = [(n, p or positions.get(key(n))) for n, p in saved]
    names = {key(n) for n, _ in filled}
    return filled + [(n, p) for n, p in known if key(n) not in names]


async def ensure_match_context(db, payload: dict, work_id) -> None:
    """T34: requests made before test.32 stored no matcher context; read it from the catalog
    now (in memory only, so the read-only replay sees the same facts as selection)."""
    if payload.get("match_context") is None and work_id:
        payload["match_context"] = await match_context(db, work_id)
    elif work_id and "series_sources" not in (payload["match_context"] or {}):
        # T39: facts frozen by an older build, before series lookups, are read again (in
        # memory) when a lookup is stored; one cheap read otherwise.
        from app.domain.series_sources import stored

        if await stored(db, [work_id]):
            payload["match_context"] = await match_context(db, work_id)
        else:
            payload["match_context"] = {**(payload["match_context"] or {}), "series_sources": None}


def request_work(payload: dict) -> dict:
    """A request's frozen work with the matcher's catalog facts (stored beside it)."""
    return {**payload["work"], "match_context": payload.get("match_context")}


def book_for(work: dict) -> bm.Book:
    """The catalog side from a frozen work dict (with an optional ``match_context``)."""
    context = work.get("match_context") or {}
    title = work.get("title") or ""
    return bm.Book(
        title=title,
        authors=[a for a in work.get("authors") or [] if a],
        series=_series(work, context),
        identifiers=_identifiers(work.get("identifiers")) | set(context.get("identifiers") or []),
        language=bm.lang_code(work.get("language") or context.get("language")),
        alternate_titles=list(context.get("alternate_titles") or []),
        siblings=list(context.get("siblings") or []),
        is_collection=bool(bm.COLLECTION_TITLE.search(title) or bm.collection_wording(title)),
        is_study_guide=bool(bm._STUDY.search(" ".join(bm.tokens(title)))),
        known_series=set(context.get("known_series") or []),
        series_positions=dict(context.get("series_positions") or {}),
    )


def candidate_for(release) -> bm.Candidate:
    """A release: its full name, structured credits (MAM), ISBN, structured language."""
    details = getattr(release, "details", {}) or {}
    language = getattr(release, "language", None)
    if details.get("language_basis") in {"release_title", "catalog_title_match"}:
        language = None  # read from the name; the matcher reads the name itself
    return bm.Candidate(
        # The source's title (MAM's without its own labels; an indexer's full name).
        text=getattr(release, "title", None) or getattr(release, "raw_title", "") or "",
        authors=[a for a in getattr(release, "authors", None) or [] if a],
        identifiers=_identifiers([getattr(release, "isbn", None)]),
        language=language,
    )


def release_verdict(release, work: dict) -> bm.Verdict:
    # The structured language field is the profile's requirement, checked separately;
    # language markers in the name still refuse (a foreign edition is not evidence).
    return bm.match(candidate_for(release), book_for(work), languages=False)


def _main_key(title: str) -> str:
    head = re.split(r"\s*[:(\[]\s*", title or "", maxsplit=1)
    rest = head[1] if len(head) > 1 else ""
    words = bm.tokens(head[0] or title)
    if rest and not bm._LABEL_SUBTITLE.search(" ".join(bm.tokens(rest))):
        words = bm.tokens(title)  # a real subtitle names its own book
    return " ".join(words[1:] if words and words[0] in bm.ARTICLES else words)


def same_book(a_title, a_authors, a_language, b_title, b_authors, b_language) -> bool:
    """Duplicate catalog records: same main title (a label subtitle aside), a shared full
    author, the same language."""
    if (bm.lang_code(a_language) or "en") != (bm.lang_code(b_language) or "en"):
        return False
    if _main_key(a_title) != _main_key(b_title):
        return False
    a = {" ".join(bm.tokens(x)) for x in a_authors or []}
    return bool(a & {" ".join(bm.tokens(x)) for x in b_authors or []})


async def match_context(db, work_id, *, provider_series: bool = True) -> dict:
    """What the matcher needs from the catalog for one requested book (stored with the
    request, so later decisions use the same facts)."""
    from uuid import UUID

    from app.db.models import CatalogSeries, SeriesMembership, Version, Work, WorkMetadataSource

    try:
        work = await db.get(Work, UUID(str(work_id)))
    except ValueError:
        return {}
    if work is None:
        return {}
    language = bm.lang_code(work.language) or "en"
    authors = [a for a in work.authors or [] if a]
    others = []
    if authors:
        others = list(
            (
                await db.execute(
                    select(Work.id, Work.title, Work.authors, Work.language)
                    .where(
                        Work.redirect_to.is_(None),
                        Work.id != work.id,
                        or_(*[Work.authors.contains([a]) for a in authors]),
                    )
                    .limit(_MAX_SIBLINGS)
                )
            ).all()
        )
    same = [
        o
        for o in others
        if same_book(work.title, authors, work.language, o.title, o.authors, o.language)
    ]
    group = [work.id, *(o.id for o in same)]
    alternates = {o.title for o in same}
    identifiers: set[str] = set()
    version_titles: set[str] = set()
    for title, lang, ids in await db.execute(
        select(Version.title, Version.language, Version.identifiers).where(
            Version.work_id.in_(group)
        )
    ):
        identifiers |= _identifiers([ids])
        if title:
            version_titles.add(title)
        if title and (bm.lang_code(lang) or language) == language:
            alternates.add(title)
    alternates.discard(work.title)
    series, known = [], set()
    # T37: the request payload reads the work's whole family (merged
    # catalog records); so does the matcher, or series facts on a merged record are lost.
    from app.domain.work_graph import family_ids

    own = set(await db.scalars(family_ids(work.id))) | {work.id} | {o.id for o in same}
    titles = {o.id: o.title for o in others}
    owner = {i: work.id for i in own}
    owner.update({o.id: o.id for o in others if o.id not in own})
    for child, parent in await db.execute(
        select(Work.id, Work.redirect_to).where(Work.redirect_to.in_(list(owner)))
    ):
        owner.setdefault(child, owner[parent])
    positions: dict[str, dict[str, str]] = {}  # series -> position -> another book's title

    def note(work_ref, name, pos, compilation=False):
        known.add(name)
        pos = None if pos is None or str(pos).strip() == "" else str(pos).strip()
        who = owner.get(work_ref)
        if who == work.id:
            row = [name, pos]
            saved = [r for r in series if bm.tokens(r[0]) == bm.tokens(name)]
            if not saved:
                series.append(row)
            elif pos is not None and saved[0][1] is None:  # T36: fill a missing position
                saved[0][1] = pos
        elif who in titles and pos is not None and not compilation:
            positions.setdefault(name, {}).setdefault(pos, titles[who])

    for work_ref, name, snap in await db.execute(
        select(SeriesMembership.work_id, CatalogSeries.name, SeriesMembership.snapshot)
        .join(CatalogSeries, CatalogSeries.id == SeriesMembership.series_id)
        .where(SeriesMembership.work_id.in_(list(owner)), SeriesMembership.present)
    ):
        if name:
            snap = snap or {}
            note(work_ref, name, snap.get("position", snap.get("series_position")))
    # T35: provider metadata declares series too (often the only series facts we hold).
    provider_rows = await db.execute(
        select(WorkMetadataSource.work_id, WorkMetadataSource.snapshot).where(
            WorkMetadataSource.work_id.in_(list(owner)), WorkMetadataSource.accepted.is_(True)
        )
    )
    for work_ref, snap in provider_rows if provider_series else ():
        entries = (snap or {}).get("series")
        for entry in entries if isinstance(entries, list) else []:
            name = entry.get("name") if isinstance(entry, dict) else None
            if name:
                pos = entry.get("position", entry.get("sequence"))
                note(work_ref, name, pos, bool(entry.get("compilation")))
    # T39: series facts looked up from Hardcover, Audible and
    # Wikidata (series_sources), and the book's full title (with its subtitle) from them.
    from app.domain.series_sources import position_source
    from app.domain.series_sources import stored as looked_up

    sourced = await looked_up(db, own) if provider_series else None
    full = (sourced or {}).get("title")
    for name, pos in (sourced or {}).get("series") or []:
        note(work.id, name, pos)
    for name, members in ((sourced or {}).get("members") or {}).items():
        known.add(name)
        own_pos = {p for n, p in (sourced or {}).get("series") or [] if bm.tokens(n) == bm.tokens(
            name)}  # fmt: skip
        for pos, value in members.items():
            # T40: this book is its own position or its full title; a
            # short title ("Krondor") never claims "Krondor: The Betrayal" as itself.
            if pos in own_pos or bm.tokens(value) in (bm.tokens(work.title), bm.tokens(full or "")):
                continue
            positions.setdefault(name, {}).setdefault(pos, value)
    if full and bm.tokens(full) != bm.tokens(work.title):
        alternates.add(full)
    # T38: series facts from every source, not one catalog field.
    # Titles that carry their series (this book's editions and the author's other books).
    for value in {work.title, *alternates} | version_titles:
        if found := series_in_title(value):
            note(work.id, found[0], found[1])
    sibling_titles: dict = {}
    if others:
        for work_ref, value in await db.execute(
            select(Version.work_id, Version.title)
            .where(Version.work_id.in_([o.id for o in others if o.id not in own]))
            .limit(4 * _MAX_SIBLINGS)
        ):
            sibling_titles.setdefault(work_ref, set()).add(value)
    for o in others:
        if o.id in own:
            continue
        for value in {o.title, *sibling_titles.get(o.id, ())}:
            if found := series_in_title(value or ""):
                known.add(found[0])
                positions.setdefault(found[0], {}).setdefault(found[1], o.title)

    # An alternate title that shares no word with the title and is also another book's
    # title or edition title, or a series name, is a series label (King of Foxes stored
    # "Conclave of Shadows"), never this book's title.
    def plain(value):
        return {w for w in bm.tokens(value) if w not in bm.ARTICLES}

    keys = {" ".join(sorted(plain(n))) for n in known}
    elsewhere = {" ".join(sorted(plain(v))) for vs in sibling_titles.values() for v in vs}
    elsewhere |= {" ".join(sorted(plain(o.title))) for o in others if o.id not in own}
    for alt in sorted(alternates):
        key = " ".join(sorted(plain(alt)))
        if (
            plain(alt)
            and not (plain(alt) & plain(work.title))
            and (key in keys or key in elsewhere)
        ):
            alternates.discard(alt)
            known.add(alt)
    group_titles = {o.title for o in same} | {work.title}
    return {
        "language": language,
        "alternate_titles": sorted(alternates),
        "siblings": sorted({o.title for o in others} - group_titles),
        "identifiers": sorted(identifiers),
        "series": series,
        "known_series": sorted(known),
        "series_positions": positions,
        # T39: which source gave the series facts (None: no stored lookup yet).
        "series_sources": position_source(sourced) if sourced else None,
    }


def file_agrees(work, facts, identified: bool = False) -> bool:
    """Embedded file tags name the requested book: every file title passes the matcher with
    the files' credits (and ISBNs)."""
    if not facts.titles:
        return False
    book = book_for({"title": work.title, "authors": work.authors, "language": work.language})
    ids = {str(i.value).upper() for i in getattr(facts, "identifiers", ()) or ()}
    if identified:
        book.identifiers |= ids
    authors = [name for names in facts.authors for name in names]
    full = [f for f in bm.title_forms(bm.Book(work.title, [])) if len(f) >= len(bm.tokens(
        work.title)) - 1]  # fmt: skip

    def names_book(title: str) -> bool:
        verdict = bm.match(bm.Candidate(title, authors=authors, identifiers=ids), book)
        if not verdict.accepted or verdict.title_span is None:
            return verdict.accepted
        # A short file title ("Atmosphere" for "Atmosphere: A Love Story") is shared by
        # other books: the release must then agree, which the checks below decide.
        words = bm.tokens(title)[verdict.title_span[0] : verdict.title_span[1]]
        return words in full

    return all(names_book(title) for title in facts.titles)


def library_names(item, work, *, languages: bool = True) -> bool:
    """The library item still names this catalog book (title + author rule)."""
    return library_choice(item, [work], languages=languages) is work


def library_choice(item, works, *, languages: bool = True) -> object | None:
    """The one catalog book a library item names, among ``works``; duplicate records of one
    book count once (the first, preferring public, non-provisional records)."""
    cand = bm.Candidate(
        item.title or "",
        authors=[a for a in item.authors or [] if a],
        identifiers=_identifiers(list((getattr(item, "identifiers", None) or {}).values())),
        # An untagged library item is taken as English (the catalog's default language).
        language=getattr(item, "language", None) or "en",
    )
    # T43: the release rules, plus "a subtitle after the full title
    # is optional" on the library side ("Dungeon Crawler Carl: A LitRPG/Gamelit Adventure").
    # The shared guard keeps "…: Book Two", "…: A Summary" and the like a different book.
    main = optional_subtitle_base(item.title or "")
    short = (
        bm.Candidate(
            main, authors=cand.authors, identifiers=cand.identifiers, language=cand.language
        )  # fmt: skip
        if main and main != (item.title or "").strip()
        else None
    )

    def full(w) -> bool:
        book = book_for({"title": w.title, "authors": w.authors, "language": w.language})
        return bm.match(cand, book, languages=languages).accepted

    def shortened(w) -> bool:
        # Only when the catalog title is that full main title, never a shorter one.
        book = book_for({"title": w.title, "authors": w.authors, "language": w.language})
        return (
            bm.tokens(w.title or "") == bm.tokens(main)
            and bm.match(short, book, languages=languages).accepted
        )

    # A catalog book with the whole library title wins over the main title alone.
    hits = [w for w in works if full(w)]
    if not hits and short:
        hits = [w for w in works if shortened(w)]
    hits.sort(key=lambda w: (w.provisional, not w.catalog_public))
    chosen: list = []
    for w in hits:
        if not any(
            same_book(w.title, w.authors, w.language, c.title, c.authors, c.language)
            for c in chosen
        ):
            chosen.append(w)
    return chosen[0] if len(chosen) == 1 else None


_PLACEHOLDERS = {"unknown", "unknown author", "unknown authors", "author", "authors", "various",
                 "various authors", "n a", "na", "none", "null", "anonymous", "anon"}  # fmt: skip


def placeholder_author(name: str, catalog_authors=()) -> bool:
    """An empty or placeholder credit ("Unknown", "Unknown Author", "Anonymous" when the
    catalog names someone else)."""
    key = " ".join(bm.tokens(name or ""))
    if not key:
        return True
    if key in {"anonymous", "anon"}:
        return not any(" ".join(bm.tokens(a)) == key for a in catalog_authors or ())
    return key in _PLACEHOLDERS


def without_placeholder_authors(facts, catalog_authors=()):
    """The file facts with placeholder credits removed (missing, not a conflict)."""
    kept = [
        [n for n in names if not placeholder_author(n, catalog_authors)]
        for names in facts.authors or []
    ]
    kept = [names for names in kept if names]
    if kept == [list(names) for names in facts.authors or []]:
        return facts
    return facts.model_copy(update={"authors": kept})


def release_names_book(work, release: dict, facts) -> bool:
    """A file without credits: every file title is the book's full title and the chosen
    release's own name and credits pass the matcher."""
    from types import SimpleNamespace

    book = book_for({"title": work.title, "authors": work.authors, "language": work.language})
    full = [f for f in bm.title_forms(bm.Book(work.title, [])) if len(f) >= len(bm.tokens(
        work.title)) - 1]  # fmt: skip
    if not all(bm.tokens(title) in full for title in facts.titles):
        return False
    chosen = SimpleNamespace(
        raw_title=release.get("raw_title") or release.get("title") or "",
        title=release.get("title") or "",
        authors=[a for a in release.get("authors") or [] if a],
        isbn=release.get("isbn"),
        details={},
        language=None,
    )
    return bm.match(candidate_for(chosen), book, languages=False).accepted
