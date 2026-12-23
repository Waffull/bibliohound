"""Holds and stalls after an automatic import has handed its files to the importer.

Once an automatic import starts its import run it shows "importing" until the library
confirms the book. A held import entry (the copy, publication or library confirmation
step), or an entry that makes no progress, used to leave that "importing" message in
place with no notification. Here every such hold or stall is copied onto the automatic
import as a structured hold reason ("Stopped at <stage>: <reason>. To fix: <fix>."),
shown on its /requests row, and sent as one notification to the approving admin, as
for every other automatic import hold (0.9.3 standing rule). No schema change: the
hold lives in the existing ``automatic_imports.state``/``message``/``evidence`` columns.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from app.db.models import (
    AuditEvent,
    AutomaticImport,
    ImportDestination,
    ImportEntry,
    NotificationEvent,
    Operation,
)
from app.importing import hold_reasons
from app.jobs.queue import enqueue

# An entry still waiting this long after the import started, with no job running for
# it, is reported as stalled. Publication and library confirmation normally take
# minutes; a published item the library has not detected already holds after 30.
STALL_AFTER = timedelta(hours=2)
WAITING_STATES = ("queued", "publishing", "awaiting-library", "awaiting-review", "needs-link")

# Exact messages written before 0.9.3-test.2 for a download-side identity check that
# compared the shared category folder around a loose file, and the device number of a
# remounted share. New messages always carry details in brackets, so an entry held with
# one of these texts has not been rechecked under the fixed rule yet: it is retried
# once by itself (no manual step), then imports or holds with its exact reason.
OLD_IDENTITY_MESSAGES = (
    "Completed-download directory identity changed",
    "Source identity or size changed since inspection",
)
# Raw publication text when the library folder already exists (publication.py).
DESTINATION_EXISTS = "Destination exists and belongs to another item"
# T17-1 (2026-12-17; live: a third Jimmy and the Crawler copy): the storage check
# words the same situation differently when an earlier attempt left a receipt. Both are
# resolved by ``resolve_destination``.
DESTINATION_TAKEN = (DESTINATION_EXISTS, "Destination belongs to another item")
ALREADY_AVAILABLE = "Already available in your library"
REQUEUE_MESSAGE = "Rechecking the downloaded file with the 0.9.3 copy-step rule"


def entry_record(entry: ImportEntry, *, stalled: bool = False) -> dict:
    """The structured hold reason for a held or stalled import entry."""
    if stalled:
        record = hold_reasons.explain(
            "The library did not confirm the book within "
            f"{int(STALL_AFTER.total_seconds() // 3600)} hours",
            code="library-confirmation-stalled",
            stage="library",
            fix="Check that BiblioHound's worker is running and the library server can see the "
            "library folder, then use Recheck",
        )
        record = hold_reasons.with_detail(
            record, f"import step: {entry.state}, last status: {entry.message}"
        )
    else:
        record = hold_reasons.explain(entry.message)
        if record["code"] == "needs-review":
            # A publication or confirmation message no rule knows: it stopped while the
            # files were being put into the library.
            record = hold_reasons.explain(
                entry.message,
                stage="library",
                code="import-step-held",
                fix="Check the library folder and library server named in the reason, then "
                "use Recheck",
            )
    book, source, destination = where(entry)
    named = "; ".join(
        part
        for part in (
            f"book: {book}" if book else "",
            f"source file: {source}" if source else "",
            f"library folder: {destination}" if destination else "",
        )
        if part
    )
    if named and named not in record["reason"]:
        record = hold_reasons.with_detail(record, named)
    record["details"] = {
        **record.get("details", {}),
        "import_entry_id": str(entry.id),
        "import_entry_state": entry.state,
        "book": book,
        "source_file": source,
        "library_folder": destination,
    }
    return record


def where(entry: ImportEntry) -> tuple[str, str, str]:
    """The book, its source file and its library folder, for hold texts (0.9.3 rule)."""
    metadata = entry.expected_metadata or {}
    spec = entry.specification or {}
    title = metadata.get("title") or ""
    authors = ", ".join(metadata.get("authors") or [])
    book = f'"{title}" by {authors}' if title and authors else (f'"{title}"' if title else "")
    files = spec.get("files") or []
    relative = spec.get("source_relative", "")
    if spec.get("source_kind") == "file" or not files:
        source = relative
    else:
        source = f"{relative}/{files[0].get('source', '')}"
    destination = (
        f"{str(spec['destination_root']).rstrip('/')}/{spec['folder']}"
        if spec.get("destination_root") and spec.get("folder")
        else ""
    )
    return book, source, destination


async def quiet_entry(db, entry: ImportEntry) -> None:
    """The entry's own "held" notification (migration 0062 trigger) is covered by the
    automatic import's one notification: take its key first, marked as already routed.
    Must run in the transaction that holds the entry (the trigger runs at commit)."""
    from uuid import uuid4

    operation = await db.get(Operation, entry.operation_id) if entry.operation_id else None
    if not operation:
        return
    await db.execute(
        insert(NotificationEvent)
        .values(
            id=uuid4(),
            key=f"import_entries:{entry.id}:operation.held",
            event_type="operation.held",
            owner_id=operation.owner_id,
            subject_id=entry.id,
            payload={
                "title": "BiblioHound notification",
                "message": "Covered by the automatic import hold notification",
                "path": "/requests",
            },
            routed_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(index_elements=[NotificationEvent.key])
    )
    await hold_reasons.quiet_operation(db, entry.operation_id)


async def automatic_for_run(db, run_id):
    # skip_locked: a Recheck holding this row locks it before its entries, the reverse
    # order; a skipped hold is picked up by the next scheduler pass instead.
    return await db.scalar(
        select(AutomaticImport)
        .where(AutomaticImport.import_run_id == run_id)
        .with_for_update(skip_locked=True)
    )


async def hold(db, row: AutomaticImport, entry: ImportEntry, *, stalled=False) -> None:
    """Hold an importing automatic import because of one of its import entries."""
    record = entry_record(entry, stalled=stalled)
    hold_reasons.apply(row, record)
    row.evidence = {
        **{key: value for key, value in row.evidence.items() if key != "finished"},
        "entry_hold": str(entry.id),
    }
    operation = await db.get(Operation, row.operation_id)
    operation.status, operation.message = "failed", row.message
    await quiet_entry(db, entry)
    await hold_reasons.notify_held(db, row)


FINISHED_STATES = ("confirmed", "skipped", "cancelled")


async def entry_state_changed(db, entry: ImportEntry) -> None:
    """Called in the transaction that sets an entry's state (``finish_state`` and
    ``confirm_observation``)."""
    if entry.state == "held" and entry.message in DESTINATION_TAKEN:
        return  # Resolved within seconds by ``resolve_destination`` (scheduler pass).
    if entry.state == "held":
        row = await automatic_for_run(db, entry.run_id)
        if row and row.state == "importing":
            await hold(db, row, entry)
    elif entry.state in FINISHED_STATES:
        row = await automatic_for_run(db, entry.run_id)
        if row:
            await settle(db, row)


async def settle(db, row: AutomaticImport) -> bool:
    """Finish an automatic import whose import entries are all done.

    ``automatic_imports`` has no "complete" state (adding one needs a migration), so
    the finished state is "importing" with a finished mark, the library's own message
    and a completed operation; the request row then shows the book as in the library.
    Any hold, including one set before this rule existed, is cleared. No notification:
    a cleared hold sends no "resolved" message.
    """
    if not row.import_run_id or row.evidence.get("finished"):
        return False
    states = list(
        await db.execute(
            select(ImportEntry.state, ImportEntry.message).where(
                ImportEntry.run_id == row.import_run_id
            )
        )
    )
    if not states or any(state not in FINISHED_STATES for state, _ in states):
        return False
    confirmed = [message for state, message in states if state == "confirmed"]
    existing = [
        message
        for state, message in states
        if state == "skipped" and message.startswith(ALREADY_AVAILABLE)
    ]
    if not confirmed and not existing:
        return False
    message = (f"Imported: {confirmed[0]}" if confirmed else existing[0])[:500]
    row.state, row.message = "importing", message
    row.evidence = {
        **{key: value for key, value in row.evidence.items() if key not in {"hold", "entry_hold"}},
        "finished": datetime.now(UTC).isoformat(),
    }
    operation = await db.get(Operation, row.operation_id)
    operation.status, operation.message = "completed", message
    return True


async def requeue(
    db, entry: ImportEntry, message: str, *, staging_moved: bool = False
) -> str | None:
    """Retry a held entry's frozen publication plan; the reason it cannot, or None.

    The same checks as the admin's retry button (``POST /imports/.../retry``).
    """
    from app.config import get_settings
    from app.domain.recovery_approvals import denial
    from app.importing.destinations import destination_configuration

    if get_settings().recovery_mode:
        return "Publication is paused for recovery"
    if (
        entry.state not in {"held", "awaiting-library"}
        or not entry.reserved
        or not entry.specification
    ):
        return "This entry cannot be retried; review or create a fresh plan"
    operation = await db.get(Operation, entry.operation_id)
    if reason := await denial(db, "operation", operation.id):
        return reason
    status = await db.scalar(
        text("SELECT status::text FROM book_queue.procrastinate_jobs WHERE id=:id"),
        {"id": operation.job_id},
    )
    if status in {"todo", "doing"}:
        return None  # Never restart a live job solely because its observation is delayed.
    destination = await db.get(ImportDestination, entry.destination_id)
    current = await destination_configuration(db, destination)
    previous = entry.configuration["destination"]

    # A retry may use a rotated token for the same server/library/paths.
    def without_generation(value):
        value = {
            **value,
            "backend": {key: item for key, item in value["backend"].items() if key != "generation"},
        }
        if staging_moved and not entry.published_at and not entry.receipt:
            # T39: BiblioHound moved staging beside the library and this entry staged nothing
            # yet; it follows the new route (``execution.current_staging``).
            value.pop("staging_path", None)
        return value

    if without_generation(previous) != without_generation(current):
        return "The frozen server, library or paths changed; resolve the mapping before retrying"
    entry.configuration = {**entry.configuration, "destination": current}
    entry.state = "awaiting-library" if entry.published_at else "queued"
    entry.message = message
    from app.importing.execution import restart_confirmation

    restart_confirmation(entry)
    operation.status, operation.message = "queued", message
    operation.job_id = await enqueue(db, "organization.publish", operation_id=str(operation.id))
    return None


async def resume(db, row: AutomaticImport, message: str) -> None:
    """Back to "importing" after its held entries were retried."""
    row.state, row.message = "importing", message
    row.evidence = {
        key: value for key, value in row.evidence.items() if key not in {"hold", "entry_hold"}
    }
    operation = await db.get(Operation, row.operation_id)
    operation.status, operation.message = "completed", message


async def recheck(db, row: AutomaticImport) -> bool:
    """Recheck on a request whose automatic import holds because of its import entries."""
    entries = list(
        await db.scalars(
            select(ImportEntry)
            .where(ImportEntry.run_id == row.import_run_id, ImportEntry.state == "held")
            .order_by(ImportEntry.id)
            .with_for_update()
        )
    )
    problems = [
        reason
        for entry in entries
        if (reason := await requeue(db, entry, "Import retry requested")) is not None
    ]
    if problems:
        return False
    await resume(db, row, "Rechecking the held import step")
    return True


async def retry_library_busy(db, limit: int = 50) -> int:
    """T42: a published book held only because its library was
    changing while BiblioHound confirmed it is checked again (the confirmation scheduler, every
    minute). Its files are in the library; nothing is published again."""
    from app.importing.execution import LIBRARY_BUSY

    entries = list(
        await db.scalars(
            select(ImportEntry)
            .where(
                ImportEntry.state == "held",
                ImportEntry.published_at.is_not(None),
                ImportEntry.message.in_(LIBRARY_BUSY),
            )
            .order_by(ImportEntry.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    runs = set()
    for entry in entries:
        if await requeue(db, entry, "The library was busy; checking the library copy again"):
            continue
        runs.add(entry.run_id)
        db.add(
            AuditEvent(
                actor_id=None, action="organization.import.library-recheck", entity_id=entry.id
            )
        )
    await db.flush()
    for run in runs:
        await after_entry_retry(db, run)
    return len(runs)


async def after_entry_retry(db, run_id) -> None:
    """The admin retried a held entry from the import page: the request follows it."""
    row = await automatic_for_run(db, run_id)
    if row and row.state == "held" and row.evidence.get("entry_hold"):
        held = await db.scalar(
            select(ImportEntry.id)
            .where(ImportEntry.run_id == run_id, ImportEntry.state == "held")
            .limit(1)
        )
        if not held:
            await resume(db, row, "Import retry requested")


async def scheduler_pass(db, limit=20) -> None:
    """Runs from the 10-second download scheduler.

    0. Automatic imports whose entries are all done are finished, clearing any hold
       (also holds set before this rule), with no notification.
    1. One-time recheck (no manual step): entries held by the old copy-step identity
       rule are retried once with the fixed rule.
    2. Held entries under an automatic import still shown as "importing" (holds from
       before this version) become visible holds with one notification.
    3. Stalls: an importing automatic import whose entry has waited longer than
       ``STALL_AFTER`` with no job running for it holds with its own reason.
    """
    done = await db.scalars(
        select(AutomaticImport)
        .where(
            AutomaticImport.import_run_id.is_not(None),
            ~AutomaticImport.evidence.has_key("finished"),
            ~exists().where(
                ImportEntry.run_id == AutomaticImport.import_run_id,
                ImportEntry.state.not_in(FINISHED_STATES),
            ),
            exists().where(
                ImportEntry.run_id == AutomaticImport.import_run_id,
                or_(
                    ImportEntry.state == "confirmed",
                    and_(
                        ImportEntry.state == "skipped",
                        ImportEntry.message.startswith(ALREADY_AVAILABLE),
                    ),
                ),
            ),
        )
        .order_by(AutomaticImport.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    for row in list(done):
        await settle(db, row)
    old = list(
        await db.scalars(
            select(ImportEntry)
            .where(ImportEntry.state == "held", ImportEntry.message.in_(OLD_IDENTITY_MESSAGES))
            .order_by(ImportEntry.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for entry in old:
        if reason := await requeue(db, entry, REQUEUE_MESSAGE):
            # Not retryable as frozen: keep it held, with the reason why, so it is not
            # picked again and the admin sees it.
            entry.message = f"{entry.message} (not rechecked: {reason})"[:500]
    await db.flush()
    taken = list(
        await db.scalars(
            select(ImportEntry)
            .where(ImportEntry.state == "held", ImportEntry.message.in_(DESTINATION_TAKEN))
            .order_by(ImportEntry.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for entry in taken:
        await resolve_destination(db, entry)
    await db.flush()
    held = await db.execute(
        select(AutomaticImport, ImportEntry)
        .join(ImportEntry, ImportEntry.run_id == AutomaticImport.import_run_id)
        .where(AutomaticImport.state == "importing", ImportEntry.state == "held")
        .order_by(AutomaticImport.id, ImportEntry.id)
        .limit(limit)
        .with_for_update(of=AutomaticImport, skip_locked=True)
    )
    seen = set()
    for row, entry in held:
        if row.id not in seen and row.state == "importing":
            seen.add(row.id)
            await hold(db, row, entry)
    # The clock is the entry's own operation: it changes when the step is queued,
    # re-queued (one-time recheck, Recheck, retry), started or finished, never only when
    # the import first started. A step with a queued or running job is not a stall.
    since = datetime.now(UTC) - STALL_AFTER
    step = aliased(Operation, name="entry_step")
    stalled = await db.execute(
        select(AutomaticImport, ImportEntry)
        .join(ImportEntry, ImportEntry.run_id == AutomaticImport.import_run_id)
        .join(step, step.id == ImportEntry.operation_id)
        .where(
            AutomaticImport.state == "importing",
            ImportEntry.state.in_(WAITING_STATES),
            step.updated_at < since,
            or_(ImportEntry.published_at.is_(None), ImportEntry.published_at < since),
            text(
                "NOT EXISTS (SELECT 1 FROM book_queue.procrastinate_jobs j "
                "WHERE j.id = entry_step.job_id AND j.status IN ('todo', 'doing'))"
            ),
        )
        .order_by(AutomaticImport.id, ImportEntry.id)
        .limit(limit)
        .with_for_update(of=AutomaticImport, skip_locked=True)
    )
    for row, entry in stalled:
        if row.id not in seen and row.state == "importing":
            seen.add(row.id)
            await hold(db, row, entry, stalled=True)


def existing_book(spec: dict) -> tuple[str, list[str], list[str]]:
    """Title, authors and media names of what already sits in the library folder."""
    import os
    import time
    from pathlib import Path

    from app.importing.filesystem import beneath, directory
    from app.importing.inspection import inspect_file

    media = (".epub", ".azw3", ".mobi", ".pdf", ".m4b", ".mp3", ".m4a")
    with (
        directory(Path(spec["destination_root"])) as root,
        beneath(root, spec["folder"], folder=True) as folder,
    ):
        names = sorted(name for name in os.listdir(folder) if name.lower().endswith(media))
        for name in names:
            with beneath(folder, name) as fd:
                metadata = inspect_file(fd, name, time.monotonic() + 60).get("metadata") or {}
            if metadata.get("title"):
                return metadata["title"], list(metadata.get("authors") or []), names
    return "", [], names


async def quiet_available(db, row) -> None:
    """Take the requester's "confirmed available" key (migration 0062 trigger on
    download_fulfillments) first, marked as already routed. Same transaction."""
    from uuid import uuid4

    from app.db.models import DownloadFulfillment

    await db.flush()
    for fulfillment in await db.scalars(
        select(DownloadFulfillment).where(DownloadFulfillment.attempt_id == row.attempt_id)
    ):
        owner = fulfillment.evidence.get("owner_id")
        if not owner:
            continue
        await db.execute(
            insert(NotificationEvent)
            .values(
                id=uuid4(),
                key=f"available:{owner}:{fulfillment.asset_id}",
                event_type="import.available",
                owner_id=owner,
                subject_id=fulfillment.id,
                payload={
                    "title": "BiblioHound notification",
                    "message": "Already available in your library (resolved hold, not sent)",
                    "path": "/library",
                },
                routed_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=[NotificationEvent.key])
        )


async def _request_target(db, row):
    from app.db.models import AcquisitionSelection, AcquisitionTarget, DownloadAttempt

    attempt = await db.get(DownloadAttempt, row.attempt_id) if row else None
    selection = await db.get(AcquisitionSelection, attempt.selection_id) if attempt else None
    target = await db.get(AcquisitionTarget, selection.target_id) if selection else None
    return selection, target


async def _requests_behind(db, entry, row, version):
    """Every request of this book behind the entry's download (T17-1).

    Found through the automatic import, or, for an import started from file review,
    through the download whose files the frozen plan imports.
    """
    from uuid import UUID

    from app.db.models import AcquisitionTarget, DownloadAttempt, FrozenImportPlan, ImportRun
    from app.domain import download_memberships
    from app.domain.work_graph import canonical_work

    attempt_id = row.attempt_id if row else None
    if attempt_id is None:
        run = await db.get(ImportRun, entry.run_id)
        plan = await db.get(FrozenImportPlan, run.plan_id) if run else None
        if plan is not None and plan.inspection_id:
            attempt_id = await db.scalar(
                select(DownloadAttempt.id)
                .where(DownloadAttempt.inspection_id == plan.inspection_id)
                .order_by(DownloadAttempt.created_at)
                .limit(1)
            )
    if attempt_id is None:
        return []
    book = (await canonical_work(db, version.work_id)).id
    pairs = []
    for selection in await download_memberships.for_attempt(db, attempt_id):
        origin = (selection.frozen or {}).get("origin_work_id")
        if origin and (await canonical_work(db, UUID(origin))).id != book:
            continue  # another book of a pack
        target = await db.get(AcquisitionTarget, selection.target_id)
        pairs.append((selection, target))
    return pairs


async def resolve_destination(db, entry: ImportEntry) -> None:
    """The library folder for this book already exists.

    1. If the library inventory has this book (by catalog record or by title and authors
       under the variant rules), the request is satisfied by that copy: nothing is copied
       or overwritten, the entry is skipped and the automatic import finishes. The
       downloaded files are left where they are (the torrent may be seeding).
    2. Otherwise the folder's own file is read and the hold says exactly what is there:
       the same book not yet in the inventory, a different book, or unidentified files.
    A hold already shown keeps its single notification; only a new hold notifies.
    """
    import asyncio
    from uuid import UUID

    from app.db.models import Version
    from app.domain import capacity
    from app.domain.download_fulfillment import reconcile_work
    from app.domain.same_book import same_book

    row = await automatic_for_run(db, entry.run_id)
    selection, target = await _request_target(db, row)
    version = await db.get(Version, entry.version_id)
    behind = await _requests_behind(db, entry, row, version)
    if selection is None and behind:
        selection, target = behind[0]
    work_id = (
        UUID(selection.frozen["origin_work_id"])
        if selection and selection.frozen.get("origin_work_id")
        else version.work_id
    )
    await reconcile_work(db, work_id)
    for _, other in behind or [(selection, target)]:
        if other is not None:
            await db.refresh(other)
    _, _, destination = where(entry)
    satisfied = [
        other is not None and other.state == "satisfied" and bool(other.satisfied_asset_id)
        for _, other in behind or [(selection, target)]
    ]
    if satisfied and all(satisfied):
        if row and row.state == "held":
            await quiet_available(db, row)  # the hold was already notified: no second one
        entry.state, entry.run_token, entry.next_check_at = "skipped", None, None
        entry.message = f"{ALREADY_AVAILABLE} ({destination}); nothing was copied"[:500]
        entry.reserved = False
        await capacity.release_import(db, entry)
        operation = await db.get(Operation, entry.operation_id) if entry.operation_id else None
        if operation:
            operation.status, operation.message = "completed", entry.message
        if row:
            await settle(db, row)
        return
    from app.db.models import Work

    work = await db.get(Work, work_id)
    try:
        title, authors, names = await asyncio.to_thread(existing_book, entry.specification)
    except Exception as error:  # noqa: BLE001 - report it in the hold instead
        title, authors, names = "", [], [f"unreadable: {hold_reasons.error_summary(error)}"]
    by = ", ".join(authors) or "unknown author"
    if title and same_book(work.title, work.authors, title, authors):
        entry.message = (
            f'The library folder already holds this book ("{title}" by {by}), but the '
            "library inventory has no item linked to it"
        )
    elif title:
        entry.message = f'The library folder holds a different book ("{title}" by {by})'
    else:
        entry.message = (
            "The library folder already exists and BiblioHound cannot identify its files"
        ) + (f" ({', '.join(names[:5])})" if names else " (no book files)")
    entry.message = entry.message[:500]
    if row and row.state == "held":
        # Already shown and notified: replace the reason, no second notification.
        hold_reasons.apply(row, entry_record(entry))
        row.evidence = {**row.evidence, "entry_hold": str(entry.id)}
        operation = await db.get(Operation, row.operation_id)
        operation.message = row.message
    elif row and row.state == "importing":
        await hold(db, row, entry)
