"""Open requests that are waiting for a download, and what this build does next (item 7).

2026-12-14: the replay must also cover requests that never downloaded (approved,
wanted, waiting), not only imports. Read-only: the replay prints this before a deploy.

A request is listed while it is open (an active reason) and a target still wants the
book (wanted or paused) with no release selected or downloading. "downloads before" counts
its earlier downloads (for example one whose files were removed, item 3).
"""

from datetime import UTC, datetime

from sqlalchemy import func, select

from app.db.models import (
    AcquisitionIntent,
    AcquisitionReason,
    AcquisitionSelection,
    AcquisitionTarget,
    DownloadAttempt,
    User,
    Work,
)


async def _true(db, intent, clause) -> bool:
    return bool(
        await db.scalar(
            select(AcquisitionIntent.id).where(AcquisitionIntent.id == intent.id, clause).limit(1)
        )
    )


async def blocking_download(db, intent) -> str:
    """Why a wanted request is not free for the re-search: its reservation is still held,
    normally by a download that has not finished importing (T15-7, 2026-12-16)."""
    from app.db.models import AcquisitionReservation, AutomaticImport

    reservations = set(
        await db.scalars(
            select(AcquisitionReservation.state)
            .join(AcquisitionTarget, AcquisitionTarget.reservation_id == AcquisitionReservation.id)
            .where(AcquisitionTarget.intent_id == intent.id, AcquisitionTarget.state == "wanted")
        )
    )
    attempt = await db.scalar(
        select(DownloadAttempt)
        .join(AcquisitionSelection, AcquisitionSelection.id == DownloadAttempt.selection_id)
        .where(AcquisitionSelection.intent_id == intent.id)
        .order_by(DownloadAttempt.created_at.desc())
        .limit(1)
    )
    held = ", ".join(sorted(reservations)) or "none"
    if attempt is None:
        return f"not searched: its reservation is {held}, with no download recorded"
    row = await db.scalar(select(AutomaticImport).where(AutomaticImport.attempt_id == attempt.id))
    where = f"download {str(attempt.id)[:8]} ({attempt.state}"
    if row is not None:
        where += f"; automatic import {row.state}: {(row.message or '')[:160]}"
    return (
        f"not searched while {where}); its reservation is {held}. It is searched again only "
        "once that download is closed (imported, cancelled or its files gone)"
    )


async def shown(db, owner, intent) -> str:
    """What this build's request page shows the owner (T20-1), not the stored text."""
    from app.api.requests import view

    if owner is None:
        return "?"
    try:
        async with db.begin_nested():
            page = await view(db, owner, intent)
    except Exception as error:  # noqa: BLE001 - the replay reports, never stops
        return f"(not readable: {str(error)[:120]})"
    messages = [target.message for target in page.targets if target.state != "cancelled"]
    return " | ".join(dict.fromkeys(messages)) or "(no open target)"


async def waiting_requests(db, now: datetime | None = None) -> list[dict]:
    from app.domain import wanted_research as research

    now = now or datetime.now(UTC)
    every = research.interval()
    live = (
        select(AcquisitionSelection.intent_id)
        .where(AcquisitionSelection.state.in_(["prepared", "committed"]))
        .scalar_subquery()
    )
    intents = list(
        await db.scalars(
            select(AcquisitionIntent)
            .where(
                AcquisitionIntent.id.in_(
                    select(AcquisitionReason.intent_id).where(AcquisitionReason.active.is_(True))
                ),
                AcquisitionIntent.id.in_(
                    select(AcquisitionTarget.intent_id).where(
                        AcquisitionTarget.state.in_(["wanted", "paused"])
                    )
                ),
                AcquisitionIntent.id.not_in(live),
            )
            .order_by(AcquisitionIntent.created_at, AcquisitionIntent.id)
        )
    )
    searched = await research.last_searched(db, [intent.id for intent in intents])
    # T20-2 (2026-12-18): a request paused by a held replacement search gets the
    # Darkwar rule's own action, so this list and the re-search preview agree.
    darkwar = (
        {
            item["intent"].id: item["action"]
            for item in await research.paused_recoveries(db, now, every)
        }
        if every is not None
        else {}
    )
    rows = []
    for intent in intents:
        owner = await db.get(User, intent.owner_id)
        work = await db.get(Work, intent.work_id)
        targets = list(
            await db.scalars(
                select(AcquisitionTarget)
                .where(AcquisitionTarget.intent_id == intent.id)
                .order_by(AcquisitionTarget.slot)
            )
        )
        statuses = set(
            await db.scalars(
                select(AcquisitionReason.approval_status).where(
                    AcquisitionReason.intent_id == intent.id, AcquisitionReason.active.is_(True)
                )
            )
        )
        before = await db.scalar(
            select(func.count(DownloadAttempt.id))
            .join(AcquisitionSelection, AcquisitionSelection.id == DownloadAttempt.selection_id)
            .where(AcquisitionSelection.intent_id == intent.id)
        )
        last = searched.get(intent.id)
        approval = (
            "pending"
            if "pending" in statuses
            else "approved"
            if "approved" in statuses
            else "declined"
        )
        paused = [target for target in targets if target.state == "paused"]
        if approval == "pending":
            action = "waits for an approver; once approved it downloads by itself"
        elif approval == "declined":
            action = "declined; nothing is searched"
        elif paused and not any(target.state == "wanted" for target in targets):
            rule = darkwar.get(intent.id)
            if rule == "reopen":
                action = "paused; reopened by the next hourly run (Darkwar rule)"
            elif rule and rule.startswith("reopen after "):
                action = f"paused; reopened by the hourly run after {rule[13:]} (Darkwar rule)"
            elif rule:
                action = f"paused; {rule}"
            else:
                action = f"paused: {paused[0].message}"
        elif await _true(db, intent, research._monitored()):
            action = "the release monitor searches it on release day"
        elif await _true(db, intent, research._listed()):
            action = "its automatic list searches it"
        elif await _true(db, intent, research._searching()):
            action = "a search is running now"
        elif await _true(db, intent, research._recovering()):
            action = "a replacement download is being found"
        elif not owner or not owner.active or owner.role == "viewer":
            action = "the owner's account cannot request books; nothing is searched"
        elif not await _true(db, intent, research._waiting()):
            # The re-search's own rule: only a request whose reservation is free is due.
            action = await blocking_download(db, intent)
        elif not await research.may_download(db, owner, intent):
            action = f"skipped: {research.SKIPPED_APPROVAL}"
        elif every is None:
            action = "not searched again: BOOK_WANTED_RESEARCH_HOURS is 0"
        elif last is None or last <= now - every:
            action = "searched again in the next hourly runs (due now)"
        else:
            action = f"searched again after {(last + every).isoformat(timespec='minutes')}"
        rows.append(
            {
                "shown": await shown(db, owner, intent),
                "request": str(intent.id),
                "book": work.title if work else "?",
                "owner": owner.username if owner else "?",
                "approval": approval,
                "targets": [f"{target.slot}:{target.state}" for target in targets],
                "message": next((t.message for t in targets if t.state != "cancelled"), ""),
                "downloads_before": int(before or 0),
                "last_searched": last.isoformat(timespec="minutes") if last else None,
                "action": action,
            }
        )
    return rows
