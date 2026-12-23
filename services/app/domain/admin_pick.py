"""Administrator fallback for a waiting request (T23-2, 2026-12-19; D8 stays).

Members never pick a release. On a request that is still waiting, an administrator sees
the releases its owner's last search found, each with the reason automatic selection
rejected it, and may choose one. The choice downloads **as the request's owner**, through
the same automatic selection run as every other download (route, file inspection, import
checks); only the release-name rules that rejected it are set aside, because a person
decided. Technical problems that would make the download fail stay (see ``HARD``).

``waiting_alert`` tells administrators once when a request is still waiting after
``ALERT_AFTER`` searches in a row that downloaded nothing; it repeats only after the
request has changed (a download started, or anything else ended the run of searches).
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.db.models import (
    AcquisitionIntent,
    AcquisitionTarget,
    AuditEvent,
    Operation,
    SourceResult,
    User,
)

KIND = "acquisition.auto-select"
CHOSEN = "acquisition.admin.release-chosen"
ALERT_AFTER = 3

# Problems an administrator's choice cannot set aside: the download itself would fail.
HARD = (
    "live Soulseek peer",
    "Soulseek locked",
    "Source connection changed or this observation expired",
    "Additional pack books must use",
    "Unknown seed counts require resolved torrent metadata",
    "Collection releases are never downloaded",  # T37: no fallback
)


def hard(reason: str) -> bool:
    return any(part in reason for part in HARD)


def overridden(operation, row_id) -> bool:
    """This selection is an administrator's choice of exactly this release."""
    choice = (operation.payload or {}).get("admin_choice")
    pinned = (operation.payload or {}).get("command", {}).get("result_id")
    return bool(choice and pinned and pinned == str(row_id) == choice.get("result_id"))


async def _intent(db, admin, intent_id):
    if admin.role != "admin":
        raise HTTPException(404, "Request not found")
    intent = await db.get(AcquisitionIntent, intent_id)
    if not intent:
        raise HTTPException(404, "Request not found")
    return intent


async def latest_selection(db, intent, slot):
    return await db.scalar(
        select(Operation)
        .where(
            Operation.owner_id == intent.owner_id,
            Operation.kind == KIND,
            Operation.payload["command"]["intent_id"].astext == str(intent.id),
            Operation.payload["command"]["slot"].astext == slot,
        )
        .order_by(Operation.created_at.desc(), Operation.id.desc())
        .limit(1)
    )


async def _search_open(db, operation, now):
    search = await db.get(Operation, UUID(operation.payload["command"]["search_id"]))
    if not search or search.status != "completed":
        return False
    expires = (search.payload or {}).get("expires_at")
    return bool(expires and datetime.fromisoformat(expires) > now)


async def releases(db, admin, intent_id, slot, now=None):
    """What the owner's last search found for this target, with each rejection reason."""
    now = now or datetime.now(UTC)
    intent = await _intent(db, admin, intent_id)
    operation = await latest_selection(db, intent, slot)
    if not operation:
        return {"state": "none", "searched_at": None, "items": []}
    decisions = (operation.payload or {}).get("decisions") or []
    stored = {
        str(row.id): row
        for row in await db.scalars(
            select(SourceResult).where(
                SourceResult.operation_id == UUID(operation.payload["command"]["search_id"]),
                SourceResult.owner_id == intent.owner_id,
            )
        )
    }
    open_ = operation.status == "held" and await _search_open(db, operation, now)
    items = [
        {
            "result_id": item["result_id"],
            "source": item.get("source") or "",
            "title": item.get("title") or "Untitled release",
            "reasons": item.get("reasons") or [],
            "can_choose": bool(
                open_
                and item["result_id"] in stored
                and stored[item["result_id"]].expires_at > now
                and not any(hard(r) for r in item.get("reasons") or [])
            ),
        }
        for item in decisions
    ]
    state = (
        "running"
        if operation.status in {"queued", "running"}
        else "ready"
        if open_ and any(i["can_choose"] for i in items)
        else "expired"
        if decisions
        else "none"
    )
    return {"state": state, "searched_at": operation.created_at, "items": items}


async def choose(db, admin, intent_id, slot, result_id: UUID):
    """Download one found release for this request, as its owner."""
    from app.domain import automatic_routes, automatic_selection
    from app.domain.acquisition import RequestOptions
    from app.domain.permissions import (
        approval_dispatch,
        approved_request,
        download_authorization,
    )
    from app.importing.hold_reasons import quiet_operation

    intent = await _intent(db, admin, intent_id)
    owner = await db.get(User, intent.owner_id)
    if not owner or not owner.active or owner.role == "viewer":
        raise HTTPException(409, "The owner's account cannot request books")
    target = await db.scalar(
        select(AcquisitionTarget).where(
            AcquisitionTarget.intent_id == intent.id, AcquisitionTarget.slot == slot
        )
    )
    if not target or target.state != "wanted":
        raise HTTPException(409, "This request is not waiting for a release")
    previous = await latest_selection(db, intent, slot)
    if not previous or previous.status != "held":
        raise HTTPException(409, "Search this request first; its last search is not finished")
    if not any(
        d.get("result_id") == str(result_id) for d in previous.payload.get("decisions") or []
    ):
        raise HTTPException(404, "Source release not found")
    found = await releases(db, admin, intent_id, slot)
    item = next(i for i in found["items"] if i["result_id"] == str(result_id))
    if not item["can_choose"]:
        raise HTTPException(
            409,
            "These search results expired or this release cannot be downloaded; "
            "use Search now and choose again",
        )
    command = dict(previous.payload["command"])
    command.update(result_id=str(result_id), download_when_ready=True)
    body = automatic_selection.AutomaticSelectionInput.model_validate(command)
    options = RequestOptions.model_validate(intent.specification)
    token = approval_dispatch.set(False)
    grant = download_authorization.set(options)
    # An administrator choosing a release for this request approves that download.
    approval = approved_request.set(True)
    try:
        automatic_routes.permitted(owner)
        operation = await automatic_selection.begin(
            db, owner, body, f"admin-choice:{intent.id}:{slot}:{result_id}"
        )
    finally:
        approved_request.reset(approval)
        download_authorization.reset(grant)
        approval_dispatch.reset(token)
    if not (operation.payload or {}).get("admin_choice"):
        operation.payload = {
            **operation.payload,
            "admin_choice": {"by": str(admin.id), "result_id": str(result_id)},
        }
        await quiet_operation(db, operation.id)
        db.add(
            AuditEvent(
                actor_id=admin.id,
                action=CHOSEN,
                entity_id=intent.id,
                detail={
                    "owner_id": str(intent.owner_id),
                    "slot": slot,
                    "result_id": str(result_id),
                    "title": item["title"],
                    "set_aside": item["reasons"],
                    "operation_id": str(operation.id),
                },
            )
        )
    return intent, operation


async def waiting_alert(db, operation):
    """Tell administrators once when a request is still waiting after ALERT_AFTER searches."""
    from app.domain import waiting_release
    from app.notifications.events import record_event

    command = (operation.payload or {}).get("command") or {}
    if command.get("result_id") or not command.get("intent_id"):
        return
    rows = list(
        await db.scalars(
            select(Operation)
            .where(
                Operation.owner_id == operation.owner_id,
                Operation.kind == KIND,
                Operation.payload["command"]["intent_id"].astext == command["intent_id"],
                Operation.payload["command"]["slot"].astext == command["slot"],
            )
            .order_by(Operation.created_at.desc(), Operation.id.desc())
            .limit(30)
        )
    )
    if operation not in rows:
        rows.insert(0, operation)
    streak = []
    for row in rows:
        if row.status != "held" or (row.payload or {}).get("command", {}).get("result_id"):
            break
        streak.append(row)
    if len(streak) < ALERT_AFTER:
        return
    intent = await db.get(AcquisitionIntent, UUID(command["intent_id"]))
    if not intent:
        return
    title = (operation.payload.get("work") or {}).get("title") or "A request"
    word = waiting_release.MEDIUM_WORDS.get(command["slot"], "book")
    await record_event(
        db,
        # The first search of this run of searches: a new run (after any change) alerts again.
        key=f"request.waiting:{intent.id}:{command['slot']}:{streak[-1].id}",
        event_type="request.waiting",
        owner_id=intent.owner_id,
        subject_id=intent.id,
        title=f"{title} is still waiting",
        message=(
            f"Searched {len(streak)} times without a download. "
            + waiting_release.why_waiting(operation, word)
            + " An administrator can choose a release on the Requests page."
        ),
        path="/requests",
    )


IDENTITY = "corroborate the catalog title and author"


def _reading(name, work):
    if not work.get("title"):
        return None
    # T33: the replay shows the evidence-first matcher's reading (this build's check).
    from app.domain import book_match as bm
    from app.domain.book_identity import book_for

    book = book_for(work)
    verdict = bm.match(bm.Candidate(name), book, languages=False)
    span = verdict.title_span
    words = bm.tokens(name)
    # T38: when the catalog title is not in the name, show what the
    # name's title part reads instead of an empty title.
    parts = bm.read_parts(name, book)
    return {
        "author_text": ", ".join(verdict.authors or parts["authors"]),
        "title_text": " ".join(words[span[0] : span[1]]) if span else "",
        "name_title": parts["title"],
        "labels": parts["labels"],
        "unconfirmed": verdict.unconfirmed,
        "why": verdict.reason,
        "years": [],
        "tokens": [],
        "confirmed": verdict.accepted,
    }


async def this_build(db, operation, release):
    """T25-4 (replay): this build's release checks on a stored source result, exactly as
    automatic selection runs them (eligibility with the selection's frozen profile and
    requirements). Source expiry and the blocklist are not part of it."""
    from app.db.models import Version
    from app.domain.automatic_eligibility import eligibility
    from app.domain.automatic_selection import ProfileSnapshot
    from app.domain.book_identity import ensure_match_context, request_work

    payload = operation.payload
    await ensure_match_context(db, payload, (payload.get("work") or {}).get("id"))
    rule = payload["requirements"]
    version = (
        await db.get(Version, UUID(str(rule["version_id"]))) if rule.get("version_id") else None
    )
    problems = eligibility(
        release,
        request_work(payload),
        rule,
        ProfileSnapshot.model_validate(payload["profile"]).preferences,
        version=version,
        unattended=payload["command"].get("download_when_ready", False),
        catalog=payload.get("pack_catalog"),
    )
    return "accepts" if not problems else f"rejects ({'; '.join(problems)})"


def name_verdict(decision, work):
    """T25-4: the result expired, so only the title and author can be checked again, from
    the stored name (indexers) or the stored title and credits (sources that credit the
    author separately)."""

    unknown = "other checks unknown (result expired)"
    if not work.get("title"):
        return f"unknown: the selection stored no catalog book; {unknown}"
    authors = [a for a in decision.get("authors") or [] if a]
    title = decision.get("release_title")
    if authors and title:
        from app.domain import book_match as bm
        from app.domain.book_identity import book_for

        verdict = bm.match(bm.Candidate(title, authors=authors), book_for(work), languages=False)
        if verdict.accepted:
            return f"accepts the title and author; {unknown}"
        return f"rejects ({verdict.reason}: {title!r} by {', '.join(authors)})"
    from app.domain import book_match as bm
    from app.domain.book_identity import book_for

    verdict = bm.match(bm.Candidate(decision.get("title") or ""), book_for(work), languages=False)
    if verdict.accepted:
        return f"accepts the title and author (from the release name); {unknown}"
    return f"rejects ({verdict.reason})"


async def rejected_evidence(db, intent, limit=10):
    """T23-1 (replay): per waiting target, up to ``limit`` releases the title and author
    check rejected, with both sides of the comparison and each check's result."""
    from app.domain.automatic_selection import release_value
    from app.domain.release_profiles import identity_checks

    out = []
    targets = await db.scalars(
        select(AcquisitionTarget).where(
            AcquisitionTarget.intent_id == intent.id, AcquisitionTarget.state == "wanted"
        )
    )
    for target in targets:
        operation = await latest_selection(db, intent, target.slot)
        if not operation:
            continue
        work = operation.payload.get("work") or {}
        decisions = operation.payload.get("decisions") or []
        rejected = [d for d in decisions if any(IDENTITY in r for r in d.get("reasons") or [])]
        # T24: the releases closest to a match first, not the first ten found.
        from app.domain.release_names import closeness

        rejected.sort(
            key=lambda d: closeness(d.get("title") or "", work) if work.get("title") else (0, 0)
        )
        stored = (
            {
                str(row.id): row
                for row in await db.scalars(
                    select(SourceResult).where(
                        SourceResult.id.in_([UUID(d["result_id"]) for d in rejected[:limit]])
                    )
                )
            }
            if rejected
            else {}
        )
        items = []
        for decision in rejected[:limit]:
            item = {
                "source": decision.get("source"),
                "release_name": decision.get("title"),
                "release_title": decision.get("release_title"),
                "release_authors": decision.get("authors"),
                "reasons": decision.get("reasons") or [],
                "checks": None,
                # How the stored name reads, even after the source result expired.
                "reading": _reading(decision.get("title") or "", work),
            }
            row = stored.get(decision["result_id"])
            if row is not None:
                try:
                    release = release_value(row)
                    item["release_title"] = getattr(release, "title", None)
                    item["release_authors"] = list(release.authors)
                    item["checks"] = identity_checks(release, work)
                    item["this_build"] = await this_build(db, operation, release)
                except Exception as error:  # an evidence line, never a crash
                    item["checks"] = {"error": f"{type(error).__name__}: {error}"}
                    item["this_build"] = f"error: {type(error).__name__}: {error}"
            else:
                item["this_build"] = name_verdict(decision, work)
            items.append(item)
        out.append(
            {
                "slot": target.slot,
                "searched": operation.created_at.isoformat(timespec="minutes"),
                "catalog_title": work.get("title"),
                "catalog_authors": work.get("authors") or [],
                "catalog_series": [
                    f"{s.get('name')} #{s.get('position')}"
                    for s in work.get("series") or []
                    if isinstance(s, dict)
                ],
                "found": len(decisions),
                "rejected_by_identity": len(rejected),
                "items": items,
            }
        )
    return out
