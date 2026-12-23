"""One-time cleanup of duplicate requests.

One owner's several open requests for one book: keep the oldest, withdraw the newer ones,
and leave any that is busy (a search running, a release selected or downloading). The
proposals are the ones the replay lists (``wanted_research.duplicate_requests``).

Dry run by default; nothing changes without ``--apply``. Run inside the BiblioHound container,
which already has its database settings (no password is typed or passed):

    docker exec dewarr python -m app.duplicate_cleanup --container
    docker exec dewarr python -m app.duplicate_cleanup --container --apply

A withdrawal is exactly what the owner's own "withdraw" does: the request's active reasons
are switched off and the request is evaluated again, so its wanted targets are cancelled
and their reservations released. Each is rechecked under the book's lock before it is
withdrawn, and recorded as an ``acquisition.duplicate.withdrawn`` audit event. Running it
again finds nothing more to do.
"""

import argparse
import asyncio
import sys
from uuid import UUID

ACTION = "acquisition.duplicate.withdrawn"


async def run(apply: bool) -> list[dict]:
    """The proposals, each with what happened ("would withdraw", "withdrawn", "skipped")."""
    from sqlalchemy import select

    from app.db.models import AcquisitionIntent, AcquisitionReason, AuditEvent, User
    from app.db.session import session_factory
    from app.domain.acquisition import evaluate
    from app.domain.wanted_research import duplicate_requests
    from app.domain.work_graph import acquisition_lock

    async with session_factory()() as db, db.begin():
        proposals = await duplicate_requests(db)
    results = []
    for group in proposals:
        keep = next(entry["request"] for entry in group["requests"] if entry["proposal"] == "keep")
        for entry in group["requests"]:
            line = {"owner": group["owner"], "book": group["book"], **entry, "kept": keep}
            if entry["proposal"] != "cancel":
                line["result"] = entry["proposal"]
                results.append(line)
                continue
            if not apply:
                line["result"] = "would withdraw"
                results.append(line)
                continue
            async with session_factory()() as db, db.begin():
                intent = await db.get(AcquisitionIntent, UUID(entry["request"]))
                await acquisition_lock(db, intent.work_id)
                # Recheck under the lock: still a duplicate of the kept one, still not busy.
                current = next(
                    (
                        item
                        for found in await duplicate_requests(db)
                        for item in found["requests"]
                        if item["request"] == entry["request"]
                    ),
                    None,
                )
                if not current or current["proposal"] != "cancel":
                    line["result"] = "skipped (changed since the plan)"
                    results.append(line)
                    continue
                reasons = list(
                    await db.scalars(
                        select(AcquisitionReason).where(
                            AcquisitionReason.intent_id == intent.id,
                            AcquisitionReason.active.is_(True),
                        )
                    )
                )
                for reason in reasons:
                    reason.active = False
                await db.flush()
                owner = await db.get(User, intent.owner_id)
                await evaluate(db, owner, intent)
                db.add(
                    AuditEvent(
                        actor_id=None,
                        action=ACTION,
                        entity_id=intent.id,
                        detail={"kept": keep, "reasons": [str(reason.id) for reason in reasons]},
                    )
                )
            line["result"] = "withdrawn"
            results.append(line)
    return results


def report(results: list[dict], apply: bool) -> None:
    print("Duplicate request cleanup:", "APPLY" if apply else "dry run (nothing changed)")
    if not results:
        print("    no duplicate requests")
    for line in results:
        print(
            f"    {line['owner']}  {line['book']!r}  request {line['request']} "
            f"(created {line['created'][:19]}; {', '.join(line['targets']) or 'no targets'})"
            f"  ->  {line['result']}"
        )
    counts = {}
    for line in results:
        counts[line["result"]] = counts.get(line["result"], 0) + 1
    print("Summary:", ", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "-")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--container", action="store_true", help="Apply Docker environment aliases")
    parser.add_argument("--apply", action="store_true", help="Withdraw (default: dry run)")
    args = parser.parse_args()
    if args.container:
        from app.container import configure_environment

        configure_environment()
    results = asyncio.run(run(args.apply))
    report(results, args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
