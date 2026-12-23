"""Catalog records that are the same book as a requested work.

A book can sit in the library under a different catalog record than the one a request
names (a second Hardcover/Open Library record, a manual or file-created work). Upstream
only looked at the requested work's redirect family, so such a copy was invisible and
BiblioHound searched and downloaded it again. Here a work counts as the same book when its
title and authors agree under the 0.9.3 variant rules (Dr./Doctor, H.G./H. G., articles,
"Last, First" ...). Edition, language, abridgment and narrator requirements are still
checked per library item by ``acquisition.asset_satisfies``.
"""

import re

from sqlalchemy import select

from app.db.models import AssetContains, LibraryAsset, Work
from app.domain.person_names import authors_agree
from app.domain.title_matching import compatible_title

# Bounds the per-request cost: candidates are works with a library item whose title
# contains the requested title's most distinctive word.
CANDIDATE_LIMIT = 50


def _anchor(title: str) -> str | None:
    # A literal word of the stored title (canonical forms such as "doctor" for "Dr."
    # would not be found by ILIKE); the longest word is the least likely to be spelled
    # differently between records.
    found = sorted(re.findall(r"\w+", title or ""), key=len, reverse=True)
    return found[0] if found and len(found[0]) >= 3 else None


def same_book(title, authors, other_title, other_authors) -> bool:
    return bool(
        title
        and authors
        and other_authors
        and compatible_title(other_title, title)
        and authors_agree(list(authors), list(other_authors))
    )


async def same_book_ids(db, work_id) -> list:
    """Other works that are this book and have an item in a library."""
    work = await db.get(Work, work_id)
    anchor = _anchor(work.title) if work else None
    if not anchor or not work.authors:
        return []
    rows = await db.execute(
        select(Work.id, Work.title, Work.authors)
        .join(AssetContains, AssetContains.work_id == Work.id)
        .join(LibraryAsset, LibraryAsset.id == AssetContains.asset_id)
        .where(
            Work.id != work.id,
            Work.title.ilike(f"%{re.sub(r'([%_])', r'\\\1', anchor)}%", escape="\\"),
        )
        .distinct()
        .limit(CANDIDATE_LIMIT)
    )
    named = [
        identifier
        for identifier, title, authors in rows
        if same_book(work.title, work.authors, title, authors or [])
    ]
    if not named:
        return []
    # T44: a collection, another part or another number of the
    # series is another book, however alike the titles are.
    from app.domain.duplicate_books import _titles_agree, numbers_conflict, series_numbers

    others = (await db.scalars(select(Work).where(Work.id.in_(named)))).all()
    others = [other for other in others if _titles_agree(work, other)]
    numbers = await series_numbers(db, [work.id, *(other.id for other in others)])
    return [
        other.id
        for other in others
        if not numbers_conflict(numbers.get(work.id, {}), numbers.get(other.id, {}))
    ]
