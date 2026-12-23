"""A request for a collection becomes one request per book.

Collection releases are never downloaded. The books come from more than one book-list
source: the catalog's fetched series lists (series memberships) and the providers' own book
records (their series name and position). When the books cannot be determined, the request
waits for an administrator with a plain message; nothing is guessed.
"""

import re

from sqlalchemy import or_, select

from app.domain import book_match as bm

_WORDS = re.compile(
    r"\b(?:the|complete|saga|trilogy|duology|series|chronicles|omnibus|collection|"
    r"box(?:ed)?\s+set|bundle|cycle|quartet|quintet|books?|\d+(?:\s*-\s*\d+)?)\b",
    re.I,
)
UNKNOWN = (
    "The books in this collection could not be determined from the book lists, so nothing "
    "was downloaded; an administrator needs to request its books one by one."
)


def is_collection(work) -> bool:
    title = work.title or ""
    return bool(bm.COLLECTION_TITLE.search(title) or bm.collection_wording(title))


def series_key(title: str) -> str:
    """'The Darkwar Saga' -> 'darkwar' (the series name without collection words)."""
    return " ".join(bm.tokens(_WORDS.sub(" ", title or "")))


def _number(position):
    try:
        value = float(str(position).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 and value == int(value) else None


async def contents(db, owner_id, work) -> list:
    """The collection's books in series order, or [] when they cannot be determined."""
    from app.db.models import CatalogSeries, SeriesMembership, Work, WorkMetadataSource

    key = series_key(work.title)
    if not key:
        return []
    found: dict[float, set] = {}  # position -> work ids (from any source)
    for work_id, name, snap in await db.execute(
        select(SeriesMembership.work_id, CatalogSeries.name, SeriesMembership.snapshot)
        .join(CatalogSeries, CatalogSeries.id == SeriesMembership.series_id)
        .where(CatalogSeries.owner_id == owner_id, SeriesMembership.present.is_(True))
    ):
        if series_key(name) == key and not (snap or {}).get("compilation"):
            if (n := _number((snap or {}).get("position"))) is not None:
                found.setdefault(n, set()).add(work_id)
    authors = [a for a in work.authors or [] if a]
    if authors:
        rows = await db.execute(
            select(Work.id, WorkMetadataSource.snapshot)
            .join(WorkMetadataSource, WorkMetadataSource.work_id == Work.id)
            .where(
                WorkMetadataSource.accepted.is_(True),
                or_(*[Work.authors.contains([a]) for a in authors]),
            )
        )
        for work_id, snap in rows:
            for entry in (snap or {}).get("series") or []:
                if not isinstance(entry, dict) or entry.get("compilation"):
                    continue
                if series_key(entry.get("name") or "") == key:
                    if (n := _number(entry.get("position"))) is not None:
                        found.setdefault(n, set()).add(work_id)
    if not found and authors:
        # T39: the contents from the series sources (Hardcover,
        # Audible), matched to the author's books in the catalog by title.
        from app.domain.book_identity import same_book
        from app.domain.series_sources import stored, title_fits

        record = await stored(db, [work.id]) or {}
        tables = {**(record.get("members") or {}), **(record.get("contents") or {})}
        lists = [m for n, m in tables.items() if series_key(n) == key and m]
        if lists:
            siblings = list(
                (
                    await db.execute(
                        select(Work.id, Work.title, Work.authors, Work.language).where(
                            Work.redirect_to.is_(None),
                            Work.id != work.id,
                            or_(*[Work.authors.contains([a]) for a in authors]),
                        )
                    )
                ).all()
            )
            for position, title in lists[0].items():
                n = _number(position)
                ids = {
                    o.id
                    for o in siblings
                    if title_fits(o.title, title)
                    or same_book(title, authors, work.language, o.title, o.authors, o.language)
                }
                if n is not None and ids:
                    found.setdefault(n, set()).update(ids)
                elif n is not None:
                    return []  # a book of the collection is not in the catalog yet
    books = []
    for position in sorted(found):
        canonical = set()
        for work_id in found[position]:
            row = await db.get(Work, work_id)
            while row is not None and row.redirect_to is not None:
                row = await db.get(Work, row.redirect_to)
            if row is not None and row.id != work.id and not is_collection(row):
                canonical.add(row.id)
        if len(canonical) != 1:  # two books claim one place: not determined
            return []
        books.append(canonical.pop())
    # A collection holds at least two books, numbered 1..n without gaps.
    if len(books) < 2 or sorted(found) != [float(i) for i in range(1, len(books) + 1)]:
        return []
    return books


async def split(db, user, intent, work):
    """Request every book of the collection for the same owner; close the collection
    request. Returns (status, plain message)."""
    from app.db.models import AcquisitionReason, AuditEvent
    from app.domain.acquisition import RequestReason, RequestSpec, evaluate, submit

    books = await contents(db, intent.owner_id, work)
    if not books:
        return "held", UNKNOWN
    spec = RequestSpec.model_validate(intent.specification)
    receipts = []
    for book_id in books:
        child, _ = await submit(
            db,
            user,
            book_id,
            spec,
            RequestReason(),
            f"collection:{intent.id}:{book_id}",
            hold_for_approval=False,
        )
        receipts.append(str(child.id))
    for reason in await db.scalars(
        select(AcquisitionReason).where(
            AcquisitionReason.intent_id == intent.id, AcquisitionReason.active.is_(True)
        )
    ):
        reason.active = False
    await db.flush()
    await evaluate(db, user, intent)
    db.add(
        AuditEvent(
            actor_id=user.id,
            action="acquisition.collection.split",
            entity_id=intent.id,
            detail={"requests": receipts},
        )
    )
    return "completed", (
        f"This collection was split into {len(books)} book requests; each book is found and "
        "downloaded on its own, and books already in your library are skipped."
    )


_LAST_BULK = {"at": 0.0}
_BULK_EVERY = 600  # seconds; the scheduler pass runs every 10 s


async def split_existing(db) -> int:
    """T38: the split decision covers collection requests made
    before it. Every open collection request (paused ones included) is split into one
    request per book, once; when its books cannot be determined, its stored message is
    replaced by the plain one. Idempotent, at most every ten minutes."""
    import time
    from datetime import UTC, datetime, timedelta

    from app.db.models import AcquisitionIntent, AcquisitionTarget, AuditEvent, User, Work

    now = time.monotonic()
    if now - _LAST_BULK["at"] < _BULK_EVERY:
        return 0
    _LAST_BULK["at"] = now
    rows = await db.execute(
        select(AcquisitionIntent, Work)
        .join(Work, Work.id == AcquisitionIntent.work_id)
        .where(
            AcquisitionIntent.id.in_(
                select(AcquisitionTarget.intent_id).where(
                    AcquisitionTarget.state.not_in(["satisfied", "cancelled"])
                )
            ),
            or_(
                *[
                    Work.title.ilike(f"%{w}%")
                    for w in (
                        "saga",
                        "trilogy",
                        "duology",
                        "series",
                        "chronicles",
                        "omnibus",
                        "collection",
                        "box",
                        "bundle",
                        "cycle",
                        "quartet",
                        "quintet",
                        "book",
                        "novel",
                        "volume",
                        "complete",
                        "compendium",
                        " in ",
                    )
                ]
            ),  # fmt: skip
        )
        .limit(200)
    )
    split_count = 0
    recent = datetime.now(UTC) - timedelta(days=1)
    for intent, work in rows.all():
        if not is_collection(work):
            continue
        done = await db.scalar(
            select(AuditEvent.id)
            .where(
                AuditEvent.entity_id == intent.id,
                or_(
                    AuditEvent.action == "acquisition.collection.split",
                    (AuditEvent.action == "acquisition.collection.unknown")
                    & (AuditEvent.created_at >= recent),
                ),
            )
            .limit(1)
        )
        if done:
            continue
        user = await db.get(User, intent.owner_id)
        if user is None:
            continue
        async with db.begin_nested():
            status, message = await split(db, user, intent, work)
            if status == "held":
                for target in await db.scalars(
                    select(AcquisitionTarget).where(
                        AcquisitionTarget.intent_id == intent.id,
                        AcquisitionTarget.state.not_in(["satisfied", "cancelled"]),
                    )
                ):
                    target.message = message[:300]
                db.add(
                    AuditEvent(
                        actor_id=None,
                        action="acquisition.collection.unknown",
                        entity_id=intent.id,
                        detail={"title": work.title},
                    )
                )
            else:
                split_count += 1
    return split_count


async def split_preview(db) -> list[dict]:
    """For the read-only replay: what ``split_existing`` would do with each open collection
    request (nothing is written)."""
    from app.db.models import AcquisitionIntent, AcquisitionTarget, Work

    out = []
    rows = await db.execute(
        select(AcquisitionIntent, Work)
        .join(Work, Work.id == AcquisitionIntent.work_id)
        .where(
            AcquisitionIntent.id.in_(
                select(AcquisitionTarget.intent_id).where(
                    AcquisitionTarget.state.not_in(["satisfied", "cancelled"])
                )
            )
        )
    )
    for intent, work in rows.all():
        if not is_collection(work):
            continue
        books = await contents(db, intent.owner_id, work)
        titles = []
        for book_id in books:
            row = await db.get(Work, book_id)
            titles.append(row.title if row else str(book_id))
        out.append(
            {
                "request": str(intent.id),
                "owner": str(intent.owner_id),
                "title": work.title,
                "books": titles,
                "action": f"split into {len(titles)} requests" if titles else UNKNOWN,
            }
        )
    return out


SPLIT_DONE = "acquisition.collection.split"


async def split_requests(db, intent_id) -> list[str]:
    """The book requests a split made for this collection request (its audit record)."""
    from app.db.models import AuditEvent

    event = await db.scalar(
        select(AuditEvent)
        .where(AuditEvent.entity_id == intent_id, AuditEvent.action == SPLIT_DONE)
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    )
    return list((event.detail or {}).get("requests") or []) if event else []


async def close_split(db, *, preview: bool = False) -> list[dict]:
    """T42: a collection request that was split is closed: its own
    request slots end with the split sentence and its last automatic selection, held at a
    check from before the split (The Darkwar Saga: "Verify a supported automatic import
    route before downloading"), is completed. Its book requests carry on by themselves.
    ``preview``: change nothing, return what would change."""
    from app.db.models import AcquisitionTarget, AuditEvent, Operation

    out = []
    split = await db.execute(
        select(AuditEvent.entity_id, AuditEvent.detail)
        .where(AuditEvent.action == SPLIT_DONE)
        .order_by(AuditEvent.created_at.desc())
        .limit(500)
    )
    for intent_id, detail in split.all():
        books = list((detail or {}).get("requests") or [])
        message = (
            f"This collection was split into {len(books)} book requests; each book is found "
            "and downloaded on its own."
        )
        targets = list(
            await db.scalars(
                select(AcquisitionTarget).where(
                    AcquisitionTarget.intent_id == intent_id,
                    AcquisitionTarget.state.not_in(["satisfied", "cancelled"]),
                )
            )
        )
        held = list(
            await db.scalars(
                select(Operation).where(
                    Operation.kind == "acquisition.auto-select",
                    Operation.status == "held",
                    Operation.payload["command"]["intent_id"].astext == str(intent_id),
                )
            )
        )
        if not targets and not held:
            continue
        out.append(
            {
                "intent_id": intent_id,
                "targets": [(t.slot, t.state, t.message) for t in targets],
                "held": [o.message for o in held],
                "requests": books,
            }
        )
        if preview:
            continue
        if targets:
            from app.db.models import AcquisitionIntent, AcquisitionReason, User
            from app.domain.acquisition import evaluate

            intent = await db.get(AcquisitionIntent, intent_id)
            owner = await db.get(User, intent.owner_id) if intent else None
            active = await db.scalar(
                select(AcquisitionReason.id)
                .where(AcquisitionReason.intent_id == intent_id, AcquisitionReason.active.is_(True))
                .limit(1)
            )
            if intent is not None and owner is not None and not active:
                # No active reason since the split: the request's slots end (reservations
                # released as for any closed request), with the split sentence.
                await evaluate(db, owner, intent)
                for target in targets:
                    if target.state == "cancelled":
                        target.message = message[:300]
        for operation in held:
            operation.status, operation.message = "completed", message
            operation.payload = {**operation.payload, "token": None}
    return out
