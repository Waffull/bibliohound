"""Requests whose search found no release at all.

Nobody can act on an empty release list, so such a request is not "needs review" and
never counts as needing attention. It waits, and says why in plain words:

* the book is not out in the requested format yet (from the catalog's editions), or
* it is out, but no release has been found yet.

A search that found candidates which all failed stays "needs review" and lists each
candidate with the reason it was rejected.
"""

from collections import Counter
from datetime import UTC, date, datetime

from sqlalchemy import select

from app.db.models import WorkMetadataSource
from app.domain.work_graph import family_ids


def timing(last: datetime | None, now: datetime | None = None) -> str:
    """When the request was last searched and is next searched automatically, with times
    in the display time zone (T22, 2026-12-18). The one place that says it."""
    from app.domain.display_time import shown
    from app.domain.wanted_research import interval

    every = interval()
    now = now or datetime.now(UTC)
    if last is None:
        if every is None:
            return "Not searched yet. Automatic searching is turned off."
        return "Not searched yet. It is searched at the next hourly run."
    text = f"Last searched {shown(last)}. "
    if every is None:
        return text + "Automatic searching is turned off."
    upcoming = last + every
    if upcoming <= now:
        return text + "Next automatic search: at the next hourly run."
    return text + f"Next automatic search: within an hour after {shown(upcoming)}."


def search_again(last: datetime) -> str:
    return "Not found yet. " + timing(last)


# T22 (2026-12-18): why nothing was downloaded, in plain words, for any viewer.
# (substring of the selection reason, plural phrase, singular phrase)
PLAIN_REASONS = (
    (
        "corroborate the catalog title and author",
        "are not clearly this book (title or author differ)",
        "is not clearly this book (title or author differ)",
    ),
    (
        "blocklisted",
        "were blocked after an earlier failed download",
        "was blocked after an earlier failed download",
    ),
    ("seeder", "have nobody sharing them", "has nobody sharing it"),
    (
        "preferred media format",
        "are not in a format this request accepts",
        "is not in a format this request accepts",
    ),
    ("partial content", "are only part of the book", "is only part of the book"),
    ("one part of a larger", "are only part of the book", "is only part of the book"),
    (
        "requested medium",
        "do not say whether they are an ebook or an audiobook",
        "does not say whether it is an ebook or an audiobook",
    ),
    (
        "required language",
        "are not confirmed to be in the requested language",
        "is not confirmed to be in the requested language",
    ),
    (
        "abridg",
        "are not confirmed to be the requested (un)abridged version",
        "is not confirmed to be the requested (un)abridged version",
    ),
    ("collection", "are collections of several books", "is a collection of several books"),
    (
        "format",
        "contain file types that cannot be imported",
        "contains file types that cannot be imported",
    ),
)


def _phrase(reason: str) -> tuple[str, str]:
    """(plural, singular) plain words for one selection reason."""
    for key, plural, single in PLAIN_REASONS:
        if key in reason.lower():
            return plural, single
    text = reason[:1].lower() + reason[1:].rstrip(".")
    return f"were rejected: {text}", f"was rejected: {text}"


def why_waiting(operation, word: str) -> str:
    """What the last search found and why nothing downloaded; no release names."""
    decisions = (operation.payload or {}).get("decisions") or []
    if not decisions:
        if (operation.message or "").startswith("No release qualified"):
            return "The last search found releases, but none can be downloaded automatically."
        return f"The last search found no releases for this {word}."
    counts: Counter = Counter()
    for item in decisions:
        # A release counts once per plain reason, however many checks said the same.
        for phrase in dict.fromkeys(_phrase(r) for r in item.get("reasons") or ["Not suitable"]):
            counts[phrase] += 1
    parts = [
        f"{count} {plural if count != 1 else single}"
        for (plural, single), count in counts.most_common(3)
    ]
    more = "; other reasons for the rest" if len(counts) > 3 else ""
    total = len(decisions)
    found = f"{total} release" + ("s" if total != 1 else "")
    return (
        f"The last search found {found}, but none can be downloaded automatically: "
        + "; ".join(parts)
        + more
        + "."
    )


NO_RELEASES = "No releases were found"
WAITING_FOR_FORMAT = "waiting-release"
WAITING_FOR_SOURCE = "waiting"
MEDIUM_WORDS = {"ebook": "ebook", "audio": "audiobook", "print": "print book"}


def found_nothing(operation) -> bool:
    """A held search that found no candidate release at all."""
    payload = operation.payload or {}
    return (
        operation.status == "held"
        and not payload.get("command", {}).get("result_id")
        and not payload.get("decisions")
        and (operation.message or "").startswith(NO_RELEASES)
    )


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def outlook(snapshots, medium: str, today: date) -> dict:
    """What the catalog says about the requested format: out, coming, or unknown."""
    out, coming, other = False, [], set()
    known = False
    for snapshot in snapshots:
        for edition in (snapshot or {}).get("editions") or []:
            kind = edition.get("medium") or "unknown"
            if kind == "unknown":
                continue
            known = True
            day = _day(edition.get("release_date"))
            year = edition.get("publication_year")
            released = (day <= today) if day else (year is None or int(year) <= today.year)
            if kind == medium:
                if released:
                    out = True
                elif day:
                    coming.append(day)
            elif released:
                other.add(kind)
    return {
        "known": known,
        "out": out or not known,
        "expected": min(coming).isoformat() if coming else None,
        "available_as": sorted(MEDIUM_WORDS.get(kind, kind) for kind in other),
    }


def next_search(last: datetime | None, now: datetime | None = None) -> str:
    """When the book is searched again, as the end of a sentence."""
    from app.domain.display_time import shown
    from app.domain.wanted_research import interval

    every = interval()
    if every is None:
        return "automatic searching is turned off"
    now = now or datetime.now(UTC)
    if last is None or last + every <= now:
        return "it will be searched again within the hour"
    return f"it will be searched again after {shown(last + every)}"


# T36: members get one plain sentence; the per-reason detail is
# the administrators'. (substring of the selection reason, what the release could not be)
MEMBER_BLOCKERS = (
    ("required language", "confirmed as {language}"),
    ("seeder", "downloaded because nobody is sharing them"),
    ("blocklisted", "used because they failed to download before"),
    ("requested medium", "confirmed as the requested format"),
    ("preferred media format", "used in a format this request accepts"),
    ("partial content", "confirmed as the complete book"),
    ("one part of a larger", "confirmed as the complete book"),
    ("abridg", "confirmed as the requested (un)abridged version"),
    ("collection", "taken from a collection automatically"),
)
IDENTITY = "corroborate the catalog title and author"


def member_sentence(operation, word: str, last=None) -> str:
    payload = operation.payload or {}
    decisions = payload.get("decisions") or []
    when = next_search(last)
    if not decisions:
        return f"No releases of this {word} were found yet; {when}."
    named = [d for d in decisions if not any(IDENTITY in r for r in d.get("reasons") or [])]
    if not named:
        n = len(decisions)
        if n == 1:
            return f"1 release was found, but it is not this {word}; {when}."
        return f"{n} releases were found, but none of them is this {word}; {when}."
    counts: Counter = Counter()
    for item in named:
        for reason in item.get("reasons") or []:
            for key, phrase in MEMBER_BLOCKERS:
                if key in reason.lower():
                    counts[phrase] += 1
                    break
    language = _language_name((payload.get("requirements") or {}).get("language"))
    blocker = (
        counts.most_common(1)[0][0].format(language=language)
        if counts
        else "downloaded automatically"
    )
    n = len(named)
    if n == 1:
        return f"1 release of this {word} was found but it could not be {blocker}; {when}."
    return f"{n} releases of this {word} were found but none could be {blocker}; {when}."


def _language_name(code) -> str:
    from app.domain import book_match as bm

    names = {"en": "English", "de": "German", "fr": "French", "es": "Spanish", "it": "Italian",
             "nl": "Dutch", "pt": "Portuguese", "sv": "Swedish", "da": "Danish", "no": "Norwegian",
             "fi": "Finnish", "pl": "Polish", "ru": "Russian", "ja": "Japanese"}  # fmt: skip
    return names.get(bm.lang_code(code) or "", "the requested language")


async def waiting_view(
    db, work_id, slot: str, operation, last=None, *, admin: bool = True
) -> tuple[str, str]:  # ``admin`` kept for callers; everyone gets one sentence (T37)
    """(selection_status, message) for a request whose last search downloaded nothing:
    it found no release, or none it found could be downloaded automatically."""
    medium = "audio" if slot == "audio" else "ebook"
    snapshots = await db.scalars(
        select(WorkMetadataSource.snapshot).where(
            WorkMetadataSource.work_id.in_(family_ids(work_id)),
            WorkMetadataSource.accepted.is_(True),
        )
    )
    today = datetime.now(UTC).date()
    facts = outlook(list(snapshots), medium, today)
    word = MEDIUM_WORDS[medium]
    # ``last``: when the request was last searched (the re-search job or a manual search).
    last = last or operation.updated_at or operation.created_at
    if slot != "either" and not facts["out"]:
        # T37 (the plain-message rule): one sentence; the rest is in waiting_details.
        return WAITING_FOR_FORMAT, (
            f"This book isn't out as an {word} yet (expected "
            f"{facts['expected'] or 'date not announced'}); it will be fetched automatically "
            "when it comes out."
        )
    return WAITING_FOR_SOURCE, member_sentence(operation, word, last)


async def waiting_details(db, work_id, slot: str, operation, last=None, *, admin=False) -> str:
    """The folded detail behind ``waiting_view``'s sentence. Release names only for
    administrators (D8)."""
    medium = "audio" if slot == "audio" else "ebook"
    word = MEDIUM_WORDS[medium]
    snapshots = await db.scalars(
        select(WorkMetadataSource.snapshot).where(
            WorkMetadataSource.work_id.in_(family_ids(work_id)),
            WorkMetadataSource.accepted.is_(True),
        )
    )
    facts = outlook(list(snapshots), medium, datetime.now(UTC).date())
    last = last or operation.updated_at or operation.created_at
    parts = []
    if slot != "either" and not facts["out"]:
        parts.append(f"Available now as: {', '.join(facts['available_as']) or 'no other format'}.")
    parts += [why_waiting(operation, word), timing(last)]
    if admin and operation.message:
        parts.append(f"Last search: {operation.message[:2000]}")
    return " ".join(parts)
