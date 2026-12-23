"""Search again for requests that are still waiting (fork item 4, D8).

Upstream searches a request once, when it is made. A request whose search found nothing
stays "Saved to wanted" until someone searches by hand. This hourly job searches each
waiting request again at most once per ``BOOK_WANTED_RESEARCH_HOURS`` (default 20; 0 turns
it off), at most ``BOOK_WANTED_RESEARCH_BATCH`` requests per run (default 10), oldest
search first, requests never searched before first.

It always searches the **same** request (``quick_add.research``), with its saved choices
and frozen release policy, so it never creates a second request.

Requests another part of BiblioHound already searches again are left to it: a release the
release monitor is waiting for, and a book of an active automatic list. So are requests
with a search or a replacement download already running, and requests that are not
approved, or whose owner cannot download unattended (see ``may_download``).
No schema change: the last search is read from the request's ``sources.search``
operations and from this job's own audit events.

Requests paused because a replacement search after a failed download found nothing to
download (Darkwar Saga, 2026-12-17) are searched again too, at the same pace and with
their original constraints and blocklist (``paused_recoveries``); holds that need access,
approval or settings stay paused.
"""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import String, cast, exists, func, or_, select

from app.config import get_settings
from app.db.models import (
    AcquisitionIntent,
    AcquisitionReason,
    AcquisitionReservation,
    AcquisitionSelection,
    AcquisitionTarget,
    AuditEvent,
    DownloadRecovery,
    ListAcquisitionBook,
    ListAcquisitionPolicy,
    MonitoredRelease,
    Operation,
    User,
    Work,
)
from app.db.session import session_factory

log = logging.getLogger(__name__)

RESEARCHED = "acquisition.wanted.researched"
# T22 (2026-12-18): "Search now". A manual search counts as a search, so the
# automatic schedule restarts from it; one per request every MANUAL_COOLDOWN.
MANUAL_COOLDOWN = timedelta(minutes=10)
FAILED = "acquisition.wanted.research-failed"
SKIPPED_APPROVAL = "The owner cannot download unattended and no approver approved this request"


def interval() -> timedelta | None:
    hours = get_settings().wanted_research_hours
    return timedelta(hours=hours) if hours > 0 else None


def window_key(intent_id, now: datetime, every: timedelta) -> str:
    return f"research:{intent_id}:{int(now.timestamp() // every.total_seconds())}"


async def last_searched(db, intent_ids) -> dict[UUID, datetime]:
    """When each request was last searched or last tried by this job."""
    if not intent_ids:
        return {}
    request = Operation.payload["command"]["request_id"].astext
    found: dict[UUID, datetime] = {}
    rows = await db.execute(
        select(request, func.max(Operation.created_at))
        .where(
            Operation.kind == "sources.search",
            request.in_([str(identifier) for identifier in intent_ids]),
        )
        .group_by(request)
    )
    for identifier, when in rows:
        found[UUID(identifier)] = when
    rows = await db.execute(
        select(AuditEvent.entity_id, func.max(AuditEvent.created_at))
        .where(AuditEvent.action.in_([RESEARCHED, FAILED]), AuditEvent.entity_id.in_(intent_ids))
        .group_by(AuditEvent.entity_id)
    )
    for identifier, when in rows:
        found[identifier] = max(when, found.get(identifier, when))
    return found


def _waiting():
    return exists().where(
        AcquisitionTarget.intent_id == AcquisitionIntent.id,
        AcquisitionTarget.state == "wanted",
        AcquisitionReservation.id == AcquisitionTarget.reservation_id,
        AcquisitionReservation.state == "planned",
    )


def _approved():
    return exists().where(
        AcquisitionReason.intent_id == AcquisitionIntent.id,
        AcquisitionReason.active.is_(True),
        AcquisitionReason.approval_status == "approved",
    )


def _monitored():
    owned = (
        exists()
        .where(
            Operation.id == MonitoredRelease.operation_id,
            Operation.payload["intent_id"].astext == cast(AcquisitionIntent.id, String),
        )
        .correlate_except(Operation)
    )
    return exists().where(
        MonitoredRelease.owner_id == AcquisitionIntent.owner_id,
        MonitoredRelease.state.in_(["waiting", "wanted"]),
        or_(MonitoredRelease.work_id == AcquisitionIntent.work_id, owned),
    )


def _listed():
    return exists().where(
        ListAcquisitionBook.intent_id == AcquisitionIntent.id,
        ListAcquisitionPolicy.id == ListAcquisitionBook.policy_id,
        ListAcquisitionPolicy.active.is_(True),
        ListAcquisitionBook.generation == ListAcquisitionPolicy.generation,
    )


def _searching():
    from app.domain.quick_add import KIND

    return exists().where(
        Operation.kind == KIND,
        Operation.status.in_(["queued", "running"]),
        Operation.payload["intent_id"].astext == cast(AcquisitionIntent.id, String),
    )


def _recovering():
    from app.domain.download_recovery import OPEN

    return exists().where(
        AcquisitionSelection.intent_id == AcquisitionIntent.id,
        DownloadRecovery.selection_id == AcquisitionSelection.id,
        DownloadRecovery.state.in_(sorted(OPEN)),
    )


def _selecting():
    """A release is being chosen automatically, for Quick add or for a list."""
    return exists().where(
        Operation.kind == "acquisition.auto-select",
        Operation.status.in_(["queued", "running"]),
        Operation.payload["command"]["intent_id"].astext == cast(AcquisitionIntent.id, String),
    )


def _in_progress():
    """A search runs for the request, or its release is chosen or downloading."""
    return or_(
        _searching(),
        _selecting(),
        exists().where(
            AcquisitionTarget.intent_id == AcquisitionIntent.id,
            AcquisitionTarget.state == "wanted",
            AcquisitionReservation.id == AcquisitionTarget.reservation_id,
            AcquisitionReservation.state.in_(["selected", "committed"]),
        ),
    )


async def candidates(db, now: datetime, every: timedelta, limit: int):
    """Waiting requests due for a search, never-searched first, then oldest search."""
    rows = list(
        await db.scalars(
            select(AcquisitionIntent)
            .join(User, User.id == AcquisitionIntent.owner_id)
            .where(
                User.active.is_(True),
                User.role != "viewer",
                _waiting(),
                _approved(),
                ~_monitored(),
                ~_listed(),
                ~_searching(),
                ~_recovering(),
            )
            .order_by(AcquisitionIntent.created_at, AcquisitionIntent.id)
        )
    )
    searched = await last_searched(db, [row.id for row in rows])
    epoch = datetime.min.replace(tzinfo=UTC)
    due = [row for row in rows if row.id not in searched or searched[row.id] <= now - every]
    due.sort(key=lambda row: (searched.get(row.id, epoch), row.created_at, row.id))
    return due[:limit], searched


async def may_download(db, owner, intent) -> bool:
    """The owner may download this request unattended.

    D8 option 2 (2026-12-14): an owner who can auto-download, or any owner whose
    request an approver approved; it downloads as its owner, never as the approver (no
    second request). Anything else is recorded as a failed re-search.
    """
    from app.domain.acquisition import RequestOptions
    from app.domain.permissions import auto_approves, request_approved

    return auto_approves(
        owner, RequestOptions.model_validate(intent.specification)
    ) or await request_approved(db, intent)


async def run_once(now: datetime | None = None) -> list[UUID]:
    """One scheduled pass. Returns the requests a search was started for."""
    settings = get_settings()
    every = interval()
    if settings.recovery_mode or not settings.download_dispatch_enabled or every is None:
        return []
    from app.domain.duplicate_books import stricter_first
    from app.domain.quick_add import research

    now = now or datetime.now(UTC)
    started: list[UUID] = []
    async with session_factory()() as db, db.begin():
        due, searched = await candidates(db, now, every, settings.wanted_research_batch)
        # T44: requests for one book, under any of its records, are
        # searched once: the one whose release satisfies the others goes first.
        for intent in await stricter_first(db, due):
            owner = await db.get(User, intent.owner_id)
            detail = {
                "owner_id": str(intent.owner_id),
                "last_searched": searched[intent.id].isoformat() if intent.id in searched else None,
            }
            if other := await _covered(db, intent):
                db.add(
                    AuditEvent(
                        action=RESEARCHED,
                        entity_id=intent.id,
                        detail={**detail, "covered_by": str(other.id)},
                    )
                )
                continue
            if not await may_download(db, owner, intent):
                db.add(
                    AuditEvent(
                        action=FAILED,
                        entity_id=intent.id,
                        detail={**detail, "message": SKIPPED_APPROVAL},
                    )
                )
                continue
            try:
                async with db.begin_nested():
                    operation = await research(db, owner, intent, window_key(intent.id, now, every))
            except HTTPException as error:
                message = (
                    error.detail if isinstance(error.detail, str) else "Search could not start"
                )
                log.info("Re-search of request %s did not start: %s", intent.id, message)
                db.add(
                    AuditEvent(
                        actor_id=owner.id,
                        action=FAILED,
                        entity_id=intent.id,
                        detail={**detail, "message": message},
                    )
                )
                continue
            if operation is None:
                continue
            db.add(
                AuditEvent(
                    actor_id=owner.id,
                    action=RESEARCHED,
                    entity_id=intent.id,
                    detail={**detail, "operation_id": str(operation.id)},
                )
            )
            started.append(intent.id)
        # Darkwar Saga (2026-12-17): requests paused by an empty replacement search.
        for item in await paused_recoveries(db, now, every):
            if item["action"] == "reopen" and len(started) < settings.wanted_research_batch:
                from app.domain.download_recovery import reopen

                await reopen(db, item["row"], now)
                started.append(item["intent"].id)
    return started


async def paused_recoveries(db, now: datetime, every: timedelta) -> list[dict]:
    """Requests paused by a held replacement search, and what this job does with each.

    Only a replacement search that found nothing to download is reopened, at most once per
    ``every`` since it last gave up or was reopened, keeping its constraints and blocklist.
    Holds that need access, approval or settings stay paused (action "stays paused").
    """
    from app.domain.download_recovery import empty_search, last_tried

    rows = list(
        await db.execute(
            select(DownloadRecovery, AcquisitionIntent, AcquisitionTarget)
            .join(AcquisitionSelection, AcquisitionSelection.id == DownloadRecovery.selection_id)
            .join(AcquisitionIntent, AcquisitionIntent.id == AcquisitionSelection.intent_id)
            .join(AcquisitionTarget, AcquisitionTarget.id == AcquisitionSelection.target_id)
            .where(DownloadRecovery.state == "held", AcquisitionTarget.state == "paused")
            .order_by(DownloadRecovery.created_at, DownloadRecovery.id)
        )
    )
    # The newest recovery of each target decides (acquisition.evaluate does the same).
    newest = {}
    for row, intent, target in rows:
        newest[target.id] = (row, intent, target)
    tried = await last_tried(db, [row.id for row, _, _ in newest.values()])
    result = []
    for row, intent, target in newest.values():
        owner = await db.get(User, intent.owner_id)
        last = tried.get(row.id)
        due_at = (last + every) if last else now
        if not empty_search(row):
            action = f"stays paused: {row.message}"
        elif not owner or not owner.active or owner.role == "viewer":
            action = "stays paused: request access needs attention"
        elif not await db.scalar(
            select(AcquisitionIntent.id).where(AcquisitionIntent.id == intent.id, _approved())
        ):
            action = "stays paused: the request is not approved"
        elif not await may_download(db, owner, intent):
            action = f"stays paused: {SKIPPED_APPROVAL}"
        elif due_at > now:
            action = f"reopen after {due_at.isoformat(timespec='minutes')}"
        else:
            action = "reopen"
        result.append(
            {
                "row": row,
                "intent": intent,
                "target": target,
                "owner": owner,
                "last": last,
                "action": action,
            }
        )
    return result


def next_search(last: datetime) -> datetime | None:
    """When the job will next search a waiting request last searched at ``last``."""
    every = interval()
    if every is None:
        return None
    return max(last + every, datetime.now(UTC))


async def preview(db, now: datetime | None = None) -> dict:
    """What the next runs would do, read-only (for the replay before a deploy)."""
    every = interval() or timedelta(hours=20)
    now = now or datetime.now(UTC)
    base = (
        select(AcquisitionIntent.id)
        .join(User, User.id == AcquisitionIntent.owner_id)
        .where(User.active.is_(True), User.role != "viewer", _waiting(), _approved())
    )
    waiting = set(await db.scalars(base))
    elsewhere = {}
    for name, clause in (
        ("release monitor", _monitored()),
        ("automatic list", _listed()),
        ("search running", _searching()),
        ("replacement download running", _recovering()),
    ):
        elsewhere[name] = len(set(await db.scalars(base.where(clause))))
    due, searched = await candidates(db, now, every, limit=len(waiting) or 1)
    rows = []
    for intent in due:
        owner = await db.get(User, intent.owner_id)
        work = await db.get(Work, intent.work_id)
        rows.append(
            {
                "request": str(intent.id),
                "book": work.title if work else "?",
                "owner": owner.username,
                "last_searched": searched[intent.id].isoformat() if intent.id in searched else None,
                "action": "search"
                if await may_download(db, owner, intent)
                else f"skip: {SKIPPED_APPROVAL}",
            }
        )
    paused = []
    for item in await paused_recoveries(db, now, every):
        work = await db.get(Work, item["intent"].work_id)
        paused.append(
            {
                "request": str(item["intent"].id),
                "book": work.title if work else "?",
                "owner": item["owner"].username if item["owner"] else "?",
                "recovery": str(item["row"].id),
                "held": item["row"].message,
                "last": item["last"].isoformat() if item["last"] else None,
                "action": item["action"],
            }
        )
    return {
        "enabled": interval() is not None,
        "hours": every.total_seconds() / 3600,
        "paused": paused,
        "batch": get_settings().wanted_research_batch,
        "waiting": len(waiting),
        "elsewhere": elsewhere,
        "due": rows,
    }


async def _covered(db, intent):
    """The request whose download will also fill everything this one still wants, or None."""
    from app.domain.duplicate_books import covered_slots

    planned = set(
        await db.scalars(
            select(AcquisitionTarget.slot)
            .join(
                AcquisitionReservation,
                AcquisitionReservation.id == AcquisitionTarget.reservation_id,
            )
            .where(
                AcquisitionTarget.intent_id == intent.id,
                AcquisitionTarget.state == "wanted",
                AcquisitionReservation.state == "planned",
            )
        )
    )
    covered = await covered_slots(db, intent)
    return next(iter(covered.values())) if planned and planned <= covered.keys() else None


async def waiting_twins(db, intent) -> list:
    """T44: the other approved requests still open for the same book,
    by any owner and under any of its records - flagged on the card and in the replay."""
    from app.domain.duplicate_books import twins_among

    return await twins_among(db, intent, await open_requests(db))


async def open_requests(db) -> list:
    """Every approved request that still waits, searches or downloads, with its book."""
    from app.domain.duplicate_books import requested_books

    return await requested_books(db, _approved() & or_(_waiting(), _in_progress()))


async def waiting_duplicates(db) -> list[dict]:
    """Every book with more than one approved, waiting request (replay check, T43)."""
    from app.domain.duplicate_books import stricter_first

    rows = list(
        await db.scalars(
            select(AcquisitionIntent)
            .where(_waiting(), _approved())
            .order_by(AcquisitionIntent.created_at, AcquisitionIntent.id)
        )
    )
    seen, found = set(), []
    for row in rows:
        if row.id in seen:
            continue
        twins = await waiting_twins(db, row)
        if not twins:
            continue
        group = [row, *twins]
        seen.update(item.id for item in group)
        work = await db.get(Work, row.work_id)
        owners = [await db.get(User, item.owner_id) for item in group]
        ordered = await stricter_first(db, group)
        rest = [await _filled_by(db, item, ordered[0]) for item in ordered[1:]]
        found.append(
            {
                "book": work.title if work else str(row.work_id),
                "requests": [
                    f"{str(item.id)[:8]} ({owner.username if owner else '?'})"
                    for item, owner in zip(group, owners, strict=True)
                ],
                "records": len({item.work_id for item in group}),
                "searched": f"once, for {str(ordered[0].id)[:8]}; its download fills all"
                if all(rest)
                else "separately where their choices differ",
            }
        )
    return found


async def _filled_by(db, intent, leader) -> bool:
    from app.domain.duplicate_books import _slots, fills

    theirs = [row for _, row in (await _slots(db, leader)).values()]
    return all(
        any(fills(other.requirements, row.requirements) for other in theirs)
        for _, row in (await _slots(db, intent)).values()
    )


async def duplicate_requests(db) -> list[dict]:
    """One owner's several open requests for one book, read-only.

    Proposal for the one-time cleanup: keep the oldest open request, cancel the others,
    and never touch one with a download or a search in progress ("busy") or one whose
    targets are all satisfied (nothing more downloads; withdrawing it changes nothing but
    its owner's history).
    """
    from app.domain.quick_add import KIND

    open_reason = exists().where(
        AcquisitionReason.intent_id == AcquisitionIntent.id, AcquisitionReason.active.is_(True)
    )
    open_target = exists().where(
        AcquisitionTarget.intent_id == AcquisitionIntent.id, AcquisitionTarget.state != "cancelled"
    )
    rows = list(
        await db.scalars(
            select(AcquisitionIntent)
            .where(open_reason, open_target)
            .order_by(
                AcquisitionIntent.owner_id, AcquisitionIntent.work_id, AcquisitionIntent.created_at
            )
        )
    )
    groups: dict[tuple, list] = {}
    for row in rows:
        groups.setdefault((row.owner_id, row.work_id), []).append(row)
    found = []
    for (owner_id, work_id), intents in groups.items():
        if len(intents) < 2:
            continue
        owner = await db.get(User, owner_id)
        work = await db.get(Work, work_id)
        entries = []
        for intent in intents:
            targets = list(
                await db.scalars(
                    select(AcquisitionTarget)
                    .where(AcquisitionTarget.intent_id == intent.id)
                    .order_by(AcquisitionTarget.slot)
                )
            )
            reservations = [
                await db.get(AcquisitionReservation, target.reservation_id)
                for target in targets
                if target.reservation_id
            ]
            searching = await db.scalar(
                select(func.count()).where(
                    Operation.kind == KIND,
                    Operation.status.in_(["queued", "running"]),
                    Operation.payload["intent_id"].astext == str(intent.id),
                )
            )
            busy = bool(searching) or any(
                row.state in {"selected", "committed"} for row in reservations if row
            )
            entries.append(
                {
                    "request": str(intent.id),
                    "created": intent.created_at.isoformat(),
                    "targets": [f"{target.slot}:{target.state}" for target in targets],
                    "busy": busy,
                    # Every target already in the library: nothing more downloads, so a
                    # withdrawal would only rewrite the owner's history (T19, 2026-12-17).
                    "satisfied": bool(targets)
                    and all(target.state == "satisfied" for target in targets),
                }
            )
        keep = entries[0]["request"]
        for entry in entries:
            entry["proposal"] = (
                "keep"
                if entry["request"] == keep
                else "leave (busy)"
                if entry["busy"]
                else "leave (satisfied: nothing more downloads)"
                if entry["satisfied"]
                else "cancel"
            )
        found.append(
            {
                "owner": owner.username if owner else str(owner_id),
                "book": work.title if work else str(work_id),
                "requests": entries,
            }
        )
    return found


async def search_now(db, user, intent_id: UUID, now: datetime | None = None):
    """Search a waiting request now, as its owner (T22, 2026-12-18).

    Who: the request's owner and administrators. It searches exactly as the hourly job
    does (``quick_add.research``: the request's own choices, as its owner, never a new
    request, D8), so nobody picks a release. It counts as the request's last search, so the
    next automatic search is ``BOOK_WANTED_RESEARCH_HOURS`` after it. Refused, with the
    reason, while the request is not waiting (a download or search is running, it waits
    for approval, it is satisfied), and within ``MANUAL_COOLDOWN`` of the last search.
    """
    from app.domain.display_time import shown
    from app.domain.quick_add import research

    now = now or datetime.now(UTC)
    intent = await db.get(AcquisitionIntent, intent_id)
    if not intent or (intent.owner_id != user.id and user.role != "admin"):
        raise HTTPException(404, "Request not found")
    owner = await db.get(User, intent.owner_id)
    if not owner or not owner.active or owner.role == "viewer":
        raise HTTPException(409, "The owner's account cannot request books")

    def holds(clause):
        return db.scalar(
            select(AcquisitionIntent.id).where(AcquisitionIntent.id == intent.id, clause)
        )

    if not await holds(_approved()):
        raise HTTPException(
            409, "This request is waiting for approval; it is searched once approved"
        )
    if await holds(_searching()):
        raise HTTPException(409, "A search for this request is already running")
    if not await holds(_waiting()):
        raise HTTPException(
            409, "This request is not waiting for a release (it is downloading, paused or done)"
        )
    if await _covered(db, intent):
        from app.domain.quick_add import COVERED

        raise HTTPException(409, COVERED)
    if not await may_download(db, owner, intent):
        raise HTTPException(409, SKIPPED_APPROVAL)
    last = (await last_searched(db, [intent.id])).get(intent.id)
    if last and now - last < MANUAL_COOLDOWN:
        raise HTTPException(
            409,
            f"Searched at {shown(last)}; it can be searched again after "
            f"{shown(last + MANUAL_COOLDOWN)}",
        )
    key = f"manual-research:{intent.id}:{int(now.timestamp() // MANUAL_COOLDOWN.total_seconds())}"
    operation = await research(db, owner, intent, key)
    if operation is None:
        raise HTTPException(409, "This request is not waiting for a release")
    db.add(
        AuditEvent(
            actor_id=user.id,
            action=RESEARCHED,
            entity_id=intent.id,
            detail={
                "owner_id": str(intent.owner_id),
                "operation_id": str(operation.id),
                "manual": True,
                "last_searched": last.isoformat() if last else None,
            },
        )
    )
    return intent, operation
