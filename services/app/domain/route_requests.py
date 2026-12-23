"""Requests whose automatic download stopped at the route check run again once the route
is verified (T42: a request stayed paused with "Verify a
supported automatic import route before downloading" after the route was verified).

The automatic selection froze the destination revision it was started with; BiblioHound's
own staging move changes that revision, so the old selection can never pass again. A
fresh search, as the hourly re-search runs it (``quick_add.research``: the request's own
choices, as its owner), takes the current route. No admin step.
"""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.db.models import AcquisitionIntent, AuditEvent, ImportDestination, Operation, User

# The route checks of ``automatic_dispatch.approve_route`` and ``automatic.check_policy``.
ROUTE_MESSAGES = (
    "Verify a supported automatic import route before downloading",
    "This download-to-library route needs verification",
    "Automatic import approval changed; review acquisition again",
    "Automatic import approval changed; review this import",
    "Automatic import route needs verification and renewed approval",
)
RELEASED = "acquisition.route.researched"


def route_held(operation) -> bool:
    return operation.status == "held" and (operation.message or "").startswith(ROUTE_MESSAGES)


async def plan(db, *, destination_id=None, limit: int = 200) -> list[dict]:
    """Read-only: each request whose latest automatic selection holds at the route check,
    and whether a fresh search starts now ({intent, operation, ready, why})."""
    from app.domain import wanted_research
    from app.importing.route_holds import readiness

    held = list(
        await db.scalars(
            select(Operation)
            .where(
                Operation.kind == "acquisition.auto-select",
                Operation.status == "held",
            )
            .order_by(Operation.created_at.desc(), Operation.id.desc())
            .limit(2000)
        )
    )
    out, seen, ready_of = [], set(), {}
    for operation in held:
        command = (operation.payload or {}).get("command") or {}
        key = (command.get("intent_id"), command.get("slot"))
        if not key[0] or key in seen or not route_held(operation):
            continue
        latest = await db.scalar(
            select(Operation.id)
            .where(
                Operation.kind == "acquisition.auto-select",
                Operation.owner_id == operation.owner_id,
                Operation.payload["command"]["intent_id"].astext == key[0],
                Operation.payload["command"]["slot"].astext == (key[1] or ""),
            )
            .order_by(Operation.created_at.desc(), Operation.id.desc())
            .limit(1)
        )
        seen.add(key)
        if latest != operation.id:
            continue  # a newer search replaced it
        target_destination = command.get("destination_id")
        if destination_id is not None and str(destination_id) != str(target_destination):
            continue
        intent = await db.get(AcquisitionIntent, UUID(key[0]))
        if intent is None:
            continue
        if target_destination not in ready_of:
            destination = (
                await db.get(ImportDestination, UUID(str(target_destination)))
                if target_destination
                else None
            )
            ready_of[target_destination] = (
                await readiness(db, destination)
                if destination and not destination.deleted_at
                else (False, None, "the library destination was removed")
            )
        ready, policy, why = ready_of[target_destination]
        if ready:
            open_request = await db.scalar(
                select(AcquisitionIntent.id).where(
                    AcquisitionIntent.id == intent.id,
                    wanted_research._waiting(),
                    wanted_research._approved(),
                    ~wanted_research._searching(),
                )
            )
            if not open_request:
                ready, why = False, "the request is not waiting for a release"
        out.append(
            {
                "intent": intent,
                "operation": operation,
                "ready": ready,
                "why": why,
                # One fresh search per request and approved route state: a search that
                # stops at the route again waits for the next verification, never loops.
                "key": f"route-renewed:{intent.id}:{key[1]}:{policy.generation}:"
                f"{policy.configuration.get('destination_revision')}"
                if policy is not None
                else None,
            }
        )
        if len(out) >= limit:
            break
    return out


async def release(db, *, destination_id=None) -> int:
    """Start a fresh search for each ready request in ``plan``; returns how many."""
    from app.domain.quick_add import research
    from app.domain.wanted_research import may_download

    started = 0
    for item in await plan(db, destination_id=destination_id):
        if not item["ready"] or not item["key"]:
            continue
        intent, held = item["intent"], item["operation"]
        owner = await db.get(User, intent.owner_id)
        if not owner or not owner.active or owner.role == "viewer":
            continue
        if not await may_download(db, owner, intent):
            continue
        if await db.scalar(
            select(Operation.id).where(
                Operation.owner_id == owner.id, Operation.idempotency_key == item["key"]
            )
        ):
            continue  # already searched again for this route state
        try:
            async with db.begin_nested():
                operation = await research(db, owner, intent, item["key"])
        except HTTPException:
            continue
        if operation is None:
            continue
        db.add(
            AuditEvent(
                actor_id=owner.id,
                action=RELEASED,
                entity_id=intent.id,
                detail={"held_operation_id": str(held.id), "operation_id": str(operation.id)},
            )
        )
        started += 1
    return started
