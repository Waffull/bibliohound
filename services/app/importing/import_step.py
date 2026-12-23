"""Read-only look at an automatic import held at the import step (T15-1).

2026-12-16: the replay showed four held imports as "outside", which says nothing
about what happens next. This answers it without changing anything: for each held entry,
whether the per-build recheck (``automatic.recheck_import_steps_for_build``) can queue its
frozen publication plan again (the same checks as ``entry_holds.requeue``), and if so the
first publication check (``execution.context``) that would stop it, or that it would
publish now.
"""

from dataclasses import dataclass, field
from types import SimpleNamespace

from sqlalchemy import select, text

from app.config import get_settings
from app.db.models import ImportDestination, ImportEntry, Operation


@dataclass
class StepPreview:
    outcome: str  # "publish", "hold" or "waiting"
    reason: str
    entries: list[str] = field(default_factory=list)  # one line per entry


async def _requeue_problem(db, entry, operation, *, staging_moved=False):
    """What ``entry_holds.requeue`` would refuse with, or None; and the job's status.

    ``staging_moved``: the route-hold pass requeues with it (``route_holds.release``)."""
    from app.domain.recovery_approvals import denial
    from app.importing.destinations import destination_configuration

    if get_settings().recovery_mode:
        return "Publication is paused for recovery", None
    if (
        entry.state not in {"held", "awaiting-library"}
        or not entry.reserved
        or not entry.specification
    ):
        return "This entry cannot be retried; review or create a fresh plan", None
    if operation is None:
        return "This entry cannot be retried; review or create a fresh plan", None
    if reason := await denial(db, "operation", operation.id):
        return reason, None
    status = await db.scalar(
        text("SELECT status::text FROM book_queue.procrastinate_jobs WHERE id=:id"),
        {"id": operation.job_id},
    )
    if status in {"todo", "doing"}:
        return None, status
    destination = await db.get(ImportDestination, entry.destination_id)
    current = await destination_configuration(db, destination)

    def without_generation(value):
        backend = {k: v for k, v in value["backend"].items() if k != "generation"}
        value = {**value, "backend": backend}
        if staging_moved and not entry.published_at and not entry.receipt:
            value.pop("staging_path", None)
        return value

    if without_generation(entry.configuration["destination"]) != without_generation(current):
        return (
            "The frozen server, library or paths changed; resolve the mapping before retrying",
            status,
        )
    return None, status


async def _simulated(check, generations):
    """Run a read-only check as if the route-hold pass had carried these generations."""
    from app.importing.automatic import SIMULATED_GENERATION

    token = SIMULATED_GENERATION.set(generations)
    try:
        return await check
    finally:
        SIMULATED_GENERATION.reset(token)


async def _publication_problem(db, entry):
    """The first publication check that would stop this entry now, or None."""
    from app.importing import execution

    # The checks run as the publisher would see a freshly queued entry; nothing is locked
    # or written (the caller's transaction may be read-only).
    copy = SimpleNamespace(
        **{
            name: getattr(entry, name)
            for name in (
                "id",
                "run_id",
                "destination_id",
                "configuration",
                "version_id",
                "expected_metadata",
                "group_id",
                "published_at",
                "run_token",
            )
        },
        state="publishing",
    )
    try:
        _, _, integration, library = await execution.context(db, copy, entry.run_token, lock=False)
    except execution.PublicationError as error:
        return str(error)
    # T37: the stored checks passed while the live "Connecting to the
    # library" step refused; run that step's checks too (read-only GETs to the library).
    return await _live_backend_problem(db, entry, integration, library)


async def _live_backend_problem(db, entry, integration, library):
    from app.importing.backend import verify_backend
    from app.importing.execution import current_staging_route
    from app.importing.layout import check_staging_backend
    from app.importing.publication import PublicationError, PublicationSpec

    spec = PublicationSpec.model_validate(entry.specification)
    staging = await current_staging_route(db, entry, spec)
    destination = entry.configuration["destination"]
    try:
        from app.adapters.audiobookshelf import Audiobookshelf
        from app.adapters.grimmory import Grimmory
        from app.security import decrypt_secrets

        secrets = decrypt_secrets(integration.encrypted_secrets)
        factory = Grimmory if integration.kind == "grimmory" else Audiobookshelf
        secret = secrets if integration.kind == "grimmory" else secrets["token"]
        async with factory(integration.base_url, secret) as adapter:
            await verify_backend(
                adapter,
                library.external_id if library else None,
                destination["backend_path"],
                spec.destination_root,
                entry.expected_metadata["medium"],
                staging_root=staging,
                mode=spec.mode,
                workflow=destination.get("workflow") or "library",
            )
        return None
    except PublicationError as error:
        return f"{error} (checked live)"
    except Exception as error:  # noqa: BLE001 - the replay may not reach the library
        reached = f"library not reachable from here ({type(error).__name__})"
        # T38: the replay has no secret key; it reads the running
        # BiblioHound's own live check of this destination instead.
        from app.importing.live_check import latest

        live = await latest(db, entry.destination_id) if entry.destination_id else None
        if live is not None:
            when = live.get("checked_at") or "?"
            if live.get("problem"):
                return f"{live['problem']} (checked live by the running BiblioHound at {when})"
            return None
    # Fallback: the local half of the check, with the watcher state last verified.
    watcher = ((destination.get("probe") or {}).get("backend") or {}).get("watcher_enabled")
    if integration.kind == "grimmory":
        try:
            check_staging_backend(
                "grimmory",
                spec.destination_root,
                staging,
                watcher_enabled=True if watcher is None else watcher,
            )
        except ValueError as error:
            return f"{error} ({reached}; watcher assumed on)"
    return None


async def destination_preview(db, entry, row=None) -> tuple[str, str]:
    """What the destination check does with a held "library folder taken" entry (T17-1):
    ("close", why) when every request of the book behind it is satisfied, else
    ("hold", what it does next). Read-only: it does not reconcile requests first."""
    from app.db.models import Version
    from app.importing import entry_holds

    version = await db.get(Version, entry.version_id)
    selection, target = await entry_holds._request_target(db, row)
    behind = await entry_holds._requests_behind(db, entry, row, version)
    pairs = behind or [(selection, target)]
    if all(
        other is not None and other.state == "satisfied" and other.satisfied_asset_id
        for _, other in pairs
    ):
        return (
            "close",
            "The library folder is taken and every request for this book is already "
            "satisfied: the entry is skipped and nothing is copied",
        )
    return (
        "hold",
        "The library folder is taken and a request for this book is not satisfied yet: the "
        "destination check reads the folder and names the book in it",
    )


async def preview(db, row) -> StepPreview:
    entries = list(
        await db.scalars(
            select(ImportEntry)
            .where(ImportEntry.run_id == row.import_run_id)
            .order_by(ImportEntry.id)
        )
    )
    held = [entry for entry in entries if entry.state == "held"]
    from app.importing import entry_holds, route_holds

    # T42: the route-hold pass runs before the import step's retry; this
    # preview applied the stale approval and said "stays held" while live retried them.
    passes = {
        item["entry"].id: item
        for item in (
            await route_holds.plan(db, run_id=row.import_run_id, codes=route_holds.SCHEDULED)
            if row.import_run_id
            else []
        )
    }
    lines, holds, waiting, closes = [], [], [], []
    for entry in entries:
        line = f"entry {str(entry.id)[:8]} {entry.state}"
        if entry.message:
            line += f' ("{entry.message}")'
        if entry.state == "held" and entry.message in entry_holds.DESTINATION_TAKEN:
            outcome, why = await destination_preview(db, entry, row)
            (closes if outcome == "close" else holds).append(why)
            line += f"; destination check: {why}"
        elif entry.state == "held" and entry.id in passes and not passes[entry.id]["retry"]:
            why = passes[entry.id]["why"]
            holds.append(f"stays held: {why}")
            line += f"; route-hold pass leaves it held: {why}"
        elif entry.state == "held":
            # A held entry that never started has no step (no lookup with a null key).
            operation = await db.get(Operation, entry.operation_id) if entry.operation_id else None
            routed = passes.get(entry.id)
            if routed:
                line += "; the route-hold pass (every 10 minutes) retries it" + (
                    "; its approval follows the re-verified route" if routed["carry"] else ""
                )
            problem, status = await _requeue_problem(
                db, entry, operation, staging_moved=bool(routed)
            )
            line += f"; job {status or 'none'}"
            if problem:
                holds.append(problem)
                line += f"; cannot be queued again: {problem}"
            elif status in {"todo", "doing"}:
                waiting.append(status)
                line += "; its job is still queued, so it is left to run (or to the stall check)"
            elif check := await _simulated(
                _publication_problem(db, entry),
                {routed["row"].id: routed["policy"].generation}
                if routed and routed["carry"]
                else None,
            ):
                holds.append(check)
                line += f"; queued again, then stopped by: {check}"
            else:
                line += "; queued again, and every publication check passes now"
        lines.append(line)
    if not held:
        return StepPreview(
            "waiting", "No entry is held; the import step finishes on its own", lines
        )
    if holds:
        return StepPreview("hold", holds[0], lines)
    if closes and len(closes) == len(held):
        return StepPreview("close", closes[0], lines)
    if waiting:
        return StepPreview(
            "waiting",
            f"A held entry's job is still {waiting[0]}; it runs when the worker takes it",
            lines,
        )
    return StepPreview("publish", "The held entries are queued again and publish", lines)
