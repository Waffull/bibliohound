"""Downloaded files that are gone from the download folder (item 3, 2026-12-14).

BiblioHound never deletes download files (qBittorrent removals use deleteFiles=false); they
go when the download client or another tool removes them, for example a share-ratio
action that removes the torrent and its files while an import was held. A held import
cannot copy files that are gone, so when this build would import them the request is
searched for again instead (no blocklist: the release was not at fault).

Only a file that is provably gone counts: the download folder itself must be there and
readable, and the file must answer "no such file". A missing mount, a permission problem
or any other error is "unknown", and nothing is done about it.
"""

import os
import stat
from pathlib import Path

from app.importing.extra_files import is_extra

PRESENT, MISSING, UNKNOWN = "present", "missing", "unknown"
HOLD_REASON = "The downloaded files are no longer in the download folder"
RESEARCH_MESSAGE = (
    "The downloaded files are no longer in the download folder; the book is searched for again"
)


def _gone(path: Path) -> str | None:
    try:
        os.stat(path)
    except FileNotFoundError:
        return MISSING
    except OSError:
        return UNKNOWN
    return None


def file_path(snapshot, path) -> Path | None:
    """Where one inspected file is: a single-file download is the source itself."""
    snapshot = snapshot or {}
    root, relative = snapshot.get("source_path"), snapshot.get("relative_path")
    if not root or not relative:
        return None
    source = Path(root) / relative
    return source if snapshot.get("source_kind") == "file" else source / path


def file_state(snapshot, path) -> str:
    """present, missing or unknown for one inspected file, by the rule of source_state."""
    found = file_path(snapshot, path)
    if found is None:
        return UNKNOWN
    root = Path((snapshot or {}).get("source_path"))
    try:
        if not stat.S_ISDIR(os.stat(root).st_mode):
            return UNKNOWN
        os.listdir(root)
    except OSError:
        return UNKNOWN
    return _gone(found) or PRESENT


def source_state(snapshot) -> str:
    """present, missing (provably gone) or unknown, for an inspection snapshot."""
    snapshot = snapshot or {}
    root, relative = snapshot.get("source_path"), snapshot.get("relative_path")
    if not root or not relative:
        return UNKNOWN
    try:
        if not stat.S_ISDIR(os.stat(root).st_mode):
            return UNKNOWN
        os.listdir(root)
    except OSError:
        return UNKNOWN
    source = Path(root) / relative
    if state := _gone(source):
        return state
    if snapshot.get("source_kind") == "file":
        return PRESENT
    for file in snapshot.get("files") or []:
        if is_extra(file["path"]):
            continue
        if state := _gone(source / file["path"]):
            return state
    return PRESENT


def describe(snapshot) -> str:
    """One line for the replay: where the files were and what is there now."""
    snapshot = snapshot or {}
    root, relative = snapshot.get("source_path"), snapshot.get("relative_path")
    where = f"{root}/{relative}" if root and relative else "unknown location"
    state = source_state(snapshot)
    if state == PRESENT:
        return f"files present at {where}"
    if state == MISSING:
        return f"files gone from {where} (the download folder is there and readable)"
    if root and _gone(Path(root)) == MISSING:
        return f"download folder {root} is not mounted here; nothing is decided from that"
    return f"files at {where} cannot be read here (permission or mount); nothing is decided"


async def research(attempt_id):
    """Release the requests behind a download whose files are gone, for the re-search.

    Runs as its own job (``acquisition.files-gone``) so the download-member locks come
    first, as in ``download_recovery.reject_inspected``. Checks everything again: the
    download is complete, its automatic import is held for gone files and never started
    importing, nothing from it was imported, and the files are still provably gone.
    Each request's release selection is cancelled and its reservation goes back to
    planned (as a cancelled download does); the transfer's identity claim is released so
    the same release may be downloaded again. No blocklist, no recovery row.
    """
    from datetime import UTC, datetime

    from sqlalchemy import select, update

    from app.config import get_settings
    from app.db.models import (
        AcquisitionIntent,
        AcquisitionReservation,
        AuditEvent,
        AutomaticImport,
        DownloadIdentityClaim,
        DownloadInspection,
        Operation,
        User,
    )
    from app.db.session import session_factory
    from app.domain import download_memberships
    from app.domain.acquisition import evaluate
    from app.domain.download_attempts import locked
    from app.domain.download_reviews import has_imports
    from app.domain.operations import transaction_lock

    if get_settings().recovery_mode:
        return
    async with session_factory()() as db, db.begin():
        attempt, _ = await locked(db, attempt_id)
        if not attempt or attempt.state != "complete":
            return
        row = await db.scalar(
            select(AutomaticImport).where(AutomaticImport.attempt_id == attempt.id)
        )
        if not row or row.state != "held" or row.import_run_id:
            return
        await transaction_lock(db, f"automatic-import:{row.id}")
        await db.refresh(row)
        if row.state != "held" or not (row.evidence or {}).get("files_gone"):
            return
        inspection = await db.get(DownloadInspection, row.inspection_id)
        if (
            not inspection
            or await has_imports(db, inspection.id)
            or source_state(inspection.snapshot) != MISSING
        ):
            return
        members = await download_memberships.for_attempt(db, attempt.id)
        for item in members:
            item.state, item.message = "cancelled", RESEARCH_MESSAGE
            reservation = await db.get(AcquisitionReservation, item.reservation_id)
            reservation.state = "planned"
        await db.execute(
            update(DownloadIdentityClaim)
            .where(DownloadIdentityClaim.attempt_id == attempt.id)
            .values(active=False)
        )
        await db.flush()
        for item in members:
            owner = await db.get(User, item.owner_id)
            intent = await db.get(AcquisitionIntent, item.intent_id)
            if owner and intent:
                await evaluate(db, owner, intent)
        now = datetime.now(UTC).isoformat()
        row.state, row.message = "importing", f"Closed: {RESEARCH_MESSAGE}"
        row.evidence = {
            **{
                key: value
                for key, value in row.evidence.items()
                if key not in {"hold", "entry_hold"}
            },
            "finished": now,
            "closed_dead_hold": "files-gone",
        }
        operation = await db.get(Operation, row.operation_id)
        if operation:
            operation.status, operation.message = "completed", row.message
        db.add(
            AuditEvent(
                actor_id=None,
                action="acquisition.download.files-gone",
                entity_id=attempt.id,
                detail={"selections": [str(item.id) for item in members]},
            )
        )
