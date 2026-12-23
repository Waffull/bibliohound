"""T41: imports held because the library route changed.

After BiblioHound moved staging beside the library, every waiting import stopped at
"Automatic import route needs verification and renewed approval": the destination's
settings revision changed, so the stored automatic-import approval and the download-route
receipts no longer matched. Nothing re-queued them after the route was verified again.

One rule set, used by the scheduler pass, right after a route verification passes, by the
administrator's "Retry import" on the request page, and by the replay's prediction:

- a held import entry whose hold is about the route (approval, verification, destination
  or staging) is retried once the destination is ready again: automatic import enabled,
  approved by an active administrator, and the current route verified for the current
  settings revision;
- its automatic import keeps its approval across a route re-verification: when the
  policy's newest approval came from a verified download folder (or a renewal), the import
  is moved to that approval generation (audited). A real change of approval (turned off,
  another approver, settings saved by hand) is not carried over.

No schema change.
"""

import re

from sqlalchemy import select

from app.db.models import (
    AuditEvent,
    AutomaticImport,
    AutomaticImportContinuation,
    AutomaticImportPolicy,
    ImportDestination,
    ImportEntry,
    User,
)
from app.importing import hold_reasons

ROUTE_CODES = {"approval-changed", "destination"}
STAGING = re.compile(r"staging folder.*inside.*Grimmory library|watcher", re.I | re.S)
# Approvals whose generation an import may follow: given by verifying a download folder
# (or renewed by BiblioHound after a route re-verification), not saved by hand.
CARRIED_VIA = {"verified-download-folder", "route-renewed"}


def route_hold(message: str | None, codes=ROUTE_CODES) -> bool:
    """Whether a held entry's reason is about the library route."""
    from app.importing.entry_holds import DESTINATION_TAKEN

    if not message or message in DESTINATION_TAKEN:
        return False  # resolved by entry_holds.resolve_destination, never by a retry
    if STAGING.search(message):
        return True
    return hold_reasons.explain(message)["code"] in codes


# The scheduler retries only holds that readiness fully explains (the approval and the
# route check of ``automatic.check_policy``), so a retry never loops; a passed
# verification or an administrator also retries destination holds, once.
SCHEDULED = {"approval-changed"}


async def readiness(db, destination) -> tuple[bool, object | None, str]:
    """(ready, policy, why): automatic import may publish to this destination now."""
    from app.config import get_settings
    from app.importing.destination_view import view
    from app.importing.route_evidence import approved

    if get_settings().recovery_mode:
        return False, None, "BiblioHound is in recovery mode"
    policy = await db.scalar(
        select(AutomaticImportPolicy).where(AutomaticImportPolicy.destination_id == destination.id)
    )
    if not policy or not policy.enabled:
        return False, policy, "automatic import is off for this library"
    approver = await db.get(User, policy.approved_by)
    if not approver or not approver.active or approver.role != "admin":
        return False, policy, "the approving administrator is no longer an active administrator"
    current = await view(db, destination)
    if not current.publication_available or not current.probe:
        return False, policy, "the library route is not verified yet"
    if policy.configuration.get("destination_revision") != current.revision:
        return False, policy, "the library route was verified before its settings changed"
    if not approved(policy.configuration, current.probe):
        return False, policy, "no download folder is verified for the current settings"
    return True, policy, "route verified and automatic import approved"


async def carried_generation(db, policy) -> bool:
    """Whether the policy's newest approval may be followed by imports approved earlier."""
    event = await db.scalar(
        select(AuditEvent)
        .where(
            AuditEvent.entity_id == policy.id,
            AuditEvent.action.in_(
                (
                    "organization.automatic.approved",
                    "organization.automatic.renewed",
                    "organization.automatic.configured",
                    "organization.automatic.disabled",
                )
            ),
        )
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    )
    if event is None:
        return False
    if event.action == "organization.automatic.renewed":
        return True
    return (
        event.action == "organization.automatic.approved"
        and (event.detail or {}).get("via") in CARRIED_VIA
    )


def decide(ready, why, policy, row, followed) -> tuple[bool, bool, str]:
    """(retry, carry the approval generation, why) for one route-held entry.
    ``followed``: the policy's newest approval may be followed (``carried_generation``,
    or an administrator asked)."""
    if not ready or row is None:
        return ready, False, why
    if row.policy_id != policy.id:
        return False, False, "the import was approved for another library policy"
    if row.policy_generation == policy.generation:
        return True, False, why
    if followed:
        return True, True, why
    return False, False, "automatic import was approved again by hand; review it"


async def automatic_row(db, run_id):
    row = await db.scalar(select(AutomaticImport).where(AutomaticImport.import_run_id == run_id))
    if row is None:
        row = await db.scalar(
            select(AutomaticImportContinuation).where(
                AutomaticImportContinuation.import_run_id == run_id
            )
        )
    return row


async def plan(
    db, *, destination_id=None, run_id=None, admin=False, codes=ROUTE_CODES
) -> list[dict]:
    """Held import entries with a route hold and what happens to each now (read-only).

    ``admin``: an administrator asked (their action approves following the new route)."""
    query = select(ImportEntry).where(ImportEntry.state == "held").order_by(ImportEntry.id)
    if destination_id is not None:
        query = query.where(ImportEntry.destination_id == destination_id)
    if run_id is not None:
        query = query.where(ImportEntry.run_id == run_id)
    out, ready_of = [], {}
    for entry in await db.scalars(query.limit(500)):
        if not route_hold(entry.message, codes):
            continue
        if entry.destination_id not in ready_of:
            destination = await db.get(ImportDestination, entry.destination_id)
            ready_of[entry.destination_id] = (
                await readiness(db, destination)
                if destination and not destination.deleted_at
                else (False, None, "the library destination was removed")
            )
        ready, policy, why = ready_of[entry.destination_id]
        row = await automatic_row(db, entry.run_id)
        followed = bool(
            ready
            and row is not None
            and row.policy_id == policy.id
            and row.policy_generation != policy.generation
            and (admin or await carried_generation(db, policy))
        )
        ready, carry, why = decide(ready, why, policy, row, followed)
        out.append(
            {
                "entry": entry,
                "row": row,
                "policy": policy,
                "retry": ready,
                "carry": carry,
                "why": why,
            }
        )
    return out


async def release(db, *, destination_id=None, run_id=None, actor_id=None, codes=ROUTE_CODES) -> int:
    """Retry every route-held entry whose destination is ready (see ``plan``)."""
    from app.importing.entry_holds import after_entry_retry, requeue

    released = 0
    runs = set()
    for item in await plan(
        db,
        destination_id=destination_id,
        run_id=run_id,
        admin=actor_id is not None,
        codes=codes,
    ):
        if not item["retry"]:
            continue
        entry, row, policy = item["entry"], item["row"], item["policy"]
        message = (
            "Import retried by an administrator"
            if actor_id
            else "The library route was verified again; import retried"
        )
        if reason := await requeue(db, entry, message, staging_moved=True):
            item["why"] = reason
            continue
        if item["carry"]:
            before = row.policy_generation
            row.policy_generation = policy.generation
            db.add(
                AuditEvent(
                    actor_id=actor_id,
                    action="organization.automatic.carried",
                    entity_id=row.id,
                    detail={
                        "policy_id": str(policy.id),
                        "from": before,
                        "to": policy.generation,
                        "via": "administrator" if actor_id else "route-renewed",
                    },
                )  # fmt: skip
            )
        released += 1
        runs.add(entry.run_id)
    await db.flush()
    for run in runs:
        await after_entry_retry(db, run)  # the request follows its import
    return released
