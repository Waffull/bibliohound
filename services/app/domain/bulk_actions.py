"""T43: administrator actions on one, several or all selected
requests (and the imports and downloads they hold).

Each action reuses the single-item path and its checks; one item's refusal never stops
the others, and every item reports what happened in words."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.db.models import AcquisitionIntent, AcquisitionReason, AuditEvent, User

ACTIONS = ("retry", "approve", "choose-next", "reject-release", "remove")
REJECTED = "Rejected by an administrator"


async def apply(db, admin, action: str, intent_id: UUID, view) -> str:
    """Run ``action`` on one request; returns what happened. Raises HTTPException to refuse."""
    intent = await db.get(AcquisitionIntent, intent_id)
    if not intent:
        raise HTTPException(404, "Request not found")
    card = await view(db, admin, intent)
    return await HANDLERS[action](db, admin, intent, card)


async def _retry(db, admin, intent, card) -> str:
    from app.domain import download_attempts as downloads
    from app.domain import wanted_research

    done = []
    for target in card.targets:
        if target.can_retry_import and target.attempt_id:
            result = await downloads.admin_retry_import(db, admin, target.attempt_id)
            done.append(f"import retried ({result['retried']})")
        elif target.attempt_id and target.attempt_state in {"held", "uncertain"}:
            await downloads.recheck(db, admin, target.attempt_id)
            done.append("download rechecked")
    if not done and card.can_search_now:
        await wanted_research.search_now(db, admin, intent.id)
        done.append("searching now")
    if not done:
        raise HTTPException(409, "Nothing to retry: no held import or download, no search due")
    return "; ".join(done)


async def _approve(db, admin, intent, card) -> str:
    from app.domain.request_approvals import decide

    if not card.can_decide:
        raise HTTPException(409, "This request is not waiting for approval")
    await decide(
        db, admin, intent.id, "approved", None, False, "pending", f"bulk-approve:{intent.id}"
    )
    return "approved"


async def _choose_next(db, admin, intent, card) -> str:
    """The next release from the stored search: the first one that may be downloaded."""
    from app.domain import admin_pick

    chosen = []
    for target in card.targets:
        if target.state != "wanted":
            continue
        found = await admin_pick.releases(db, admin, intent.id, target.slot)
        item = next((i for i in found["items"] if i["can_choose"]), None)
        if item is None:
            continue
        await admin_pick.choose(db, admin, intent.id, target.slot, UUID(item["result_id"]))
        chosen.append(item["title"])
    if not chosen:
        raise HTTPException(
            409,
            "No other release in the stored search can be downloaded; use Search now, "
            "or Reject release for a download already made",
        )
    return "downloading " + "; ".join(chosen)


async def _reject_release(db, admin, intent, card) -> str:
    """Blocklist the release this request downloaded and search for a replacement (the
    owner's "Report a problem", for an administrator)."""
    from app.domain import download_recovery as recovery
    from app.domain.download_attempts import locked

    rejected = 0
    for target in card.targets:
        if not target.attempt_id or target.state == "satisfied":
            continue
        attempt, _ = await locked(db, target.attempt_id)
        if attempt.state not in {"complete", "held", "uncertain"}:
            continue
        rows = await recovery.failed(db, attempt, REJECTED, actor_id=admin.id)
        rejected += bool(rows)
    if not rejected:
        raise HTTPException(409, "No downloaded or held release to reject")
    return "release blocklisted; searching for a replacement"


async def _remove(db, admin, intent, card) -> str:
    """Withdraw the request for its owner (an administrator's cancel)."""
    from app.domain.acquisition import evaluate
    from app.domain.work_graph import acquisition_lock

    await acquisition_lock(db, intent.work_id)
    reasons = list(
        await db.scalars(
            select(AcquisitionReason)
            .where(AcquisitionReason.intent_id == intent.id, AcquisitionReason.active.is_(True))
            .execution_options(populate_existing=True)
        )
    )
    if not reasons:
        raise HTTPException(409, "This request is already withdrawn")
    for reason in reasons:
        reason.active = False
        db.add(
            AuditEvent(
                actor_id=admin.id,
                action="acquisition.reason.cancelled",
                entity_id=reason.id,
                detail={"by_admin": True, "owner_id": str(intent.owner_id)},
            )
        )
    await db.flush()
    owner = await db.get(User, intent.owner_id)
    await evaluate(db, owner or admin, intent)
    return "request removed"


HANDLERS = {
    "retry": _retry,
    "approve": _approve,
    "choose-next": _choose_next,
    "reject-release": _reject_release,
    "remove": _remove,
}
