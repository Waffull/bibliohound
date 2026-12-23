"""Structured hold reasons: every automatic import hold says where, why and what fixes it.

Standing rule (2026-12-09): every hold or review says in plain English (1) the
stage it stopped at, (2) the exact reason, with the actual names, files and values,
and (3) what needs fixing. The record is ``{stage, code, reason, fix, details}``; the
existing ``message`` columns get "Stopped at <stage>: <reason>. To fix: <fix>." cut to
300 characters, and the full text stays in the record.
"""

import re
from typing import Any

from app.brand import EARLIER_NAME, NAME, current_name

STAGES = ("search", "download", "processing", "import", "library")
MESSAGE_LIMIT = 300

_REVIEW = "Open the download in file review, check the files, and import or reject them"

# (pattern, code, stage, fix). The first pattern found in the reason decides. A reason
# that matches no rule still gets the import stage and the file-review fix.
RULES: tuple[tuple[str, str, str, str], ...] = (
    # Real DRM: font obfuscation alone is not held.
    (
        r"DRM-protected|not plain font obfuscation",
        "drm-protected",
        "import",
        "This file can't be imported. Reject this download and pick another release",
    ),
    # Item 3 (2026-12-14): the files were removed from the download folder while
    # held; the book is searched for again by itself.
    (
        r"no longer in the download folder",
        "files-gone",
        "download",
        "Nothing to do: the book is searched for again and downloaded once more",
    ),
    # Processing: the job or the file inspection itself failed.
    (
        r"Automatic import retries stopped",
        "automatic-job-failed",
        "processing",
        "Check the last error below, fix its cause, then use Recheck on the request",
    ),
    (
        r"File inspection (retries stopped|failed)",
        "inspection-failed",
        "processing",
        "Check the last error below, fix its cause, then retry inspection from file review",
    ),
    (
        r"File evidence changed",
        "evidence-changed",
        "processing",
        "Use Recheck on the request so the files are inspected again",
    ),
    (
        r"Some (media|files) (could not be inspected|have not passed content inspection)",
        "files-not-inspected",
        "processing",
        "Check that the listed files open and are complete, then retry inspection",
    ),
    (
        r"exceeds the automatic review limit",
        "too-many-groups",
        "processing",
        "Import this collection from file review, one book group at a time",
    ),
    (
        r"Catalog lookup failed",
        "catalog-lookup-failed",
        "import",
        "Check the catalog provider settings and the error below, then use Recheck",
    ),
    (
        r"(Catalog )?[Ll]ookup authority or (evidence|identity) changed",
        "lookup-authority-changed",
        "import",
        "Use Recheck on the request so the lookup runs again with the current request",
    ),
    (
        r"Automatic metadata lookup is disabled",
        "lookup-disabled",
        "import",
        "Turn on automatic metadata lookup, or add the edition from the file in file review",
    ),
    # Import copy step: the download's own files no longer match what was inspected.
    (
        r"Source (identity or size|bytes) changed|Source changed while|"
        r"Completed-download (folder|directory) identity changed",
        "source-changed",
        "import",
        "If the downloaded file was moved, replaced or re-downloaded, reject it in file review "
        "and search again; otherwise use Recheck",
    ),
    (
        r"library folder already holds this book",
        "library-copy-not-linked",
        "library",
        "Refresh the library inventory in BiblioHound, then use Recheck; the request is then "
        "linked to that copy and nothing is copied",
    ),
    (
        r"library folder holds a different book",
        "library-folder-other-book",
        "library",
        "Move or rename that folder in the library, or reject this download in file review, "
        "then use Recheck",
    ),
    (
        rf"library folder already exists and (?:{NAME}|{EARLIER_NAME}) cannot identify",
        "library-folder-unknown",
        "library",
        "Look at that folder: remove it if it is left over, otherwise reject this download, "
        "then use Recheck",
    ),
    (
        r"Destination (?:exists and )?belongs to another item",
        "library-folder-exists",
        "library",
        "Wait a minute: BiblioHound checks what the folder holds and links or explains it",
    ),
    (
        r"has not detected the expected item",
        "library-not-detected",
        "library",
        "Check the library server's folder mapping, file access and scan settings, then use "
        "Recheck",
    ),
    # Download: the downloaded release itself is wrong or incomplete.
    (
        r"partial content|one part of a (book|larger recording)|identifies one part",
        "partial-content",
        "download",
        "Reject this release and search again for a complete copy",
    ),
    (
        r"completeness review",
        "completeness",
        "download",
        "Check in file review that every part of the book is present, then import it",
    ),
    (
        r"Inspected files differ from the completed release",
        "release-contents-differ",
        "download",
        "Compare the files with the release in file review; reject it if it is not this book",
    ),
    (
        r"release was rejected",
        "release-rejected",
        "download",
        "Review the replacement download for this request",
    ),
    (
        r"download mapping changed|download folder|outside this automatic import route",
        "download-location",
        "download",
        "Check the download client folder mapping for this library, then use Recheck",
    ),
    # Import: the files do not prove the requested book or edition.
    (
        r"No catalog edition of this format matches",
        "no-catalog-edition",
        "import",
        "In file review, search for the book and add an edition from the file",
    ),
    (
        r"Possible catalog matches need review",
        "possible-matches",
        "import",
        "In file review, choose the right edition from the listed candidates",
    ),
    (
        r"(identifier appears on multiple catalog versions|Too many possible versions)",
        "ambiguous-edition",
        "import",
        "In file review, choose which edition these files are",
    ),
    (
        r"Several file groups could satisfy this book",
        "several-groups",
        "import",
        "In file review, keep one file group for this book and set the others aside",
    ),
    (
        r"No matching book files",
        "no-book-files",
        "import",
        "Check in file review that the download holds the book's files",
    ),
    (
        r"Embedded (title|authors) (is|are) missing or differ|Files disagree|"
        r"files name a different",
        "file-identity",
        "import",
        "Check in file review whether these files are the requested book; import or reject",
    ),
    (
        r"edition identifier|identifier assertions|Catalog identifiers do not support",
        "identifier-conflict",
        "import",
        "Check the file's ISBN or ASIN in file review and choose the matching edition",
    ),
    (
        r"narrator|abridgment|Abridgment",
        "recording-differs",
        "import",
        "Check the recording in file review; import it only if it is the requested one",
    ),
    (
        r"medium or language|language|inspected medium differ",
        "medium-or-language",
        "import",
        "Check the file's format and language; reject it or change the request",
    ),
    (
        r"[Ss]elect the (requested )?edition|catalog version changed|metadata conflict|"
        r"Choose a catalog version",
        "edition-choice",
        "import",
        "Choose the requested edition in file review",
    ),
    (
        r"Collection files|collection|reviewed book|Additional collection titles",
        "collection-mapping",
        "import",
        "Map the collection's files to its books in file review",
    ),
    (
        r"File groups changed|Inspection changed|grouping changed|Catalog matching evidence",
        "grouping-changed",
        "import",
        "Use Recheck on the request so the files are grouped and matched again",
    ),
    # Library: destination and request permissions.
    (
        r"approval changed|needs verification and renewed approval|Policy settings|"
        r"Automatic imports are turned off|approved automatic imports for this library folder",
        "approval-changed",
        "library",
        "Open the library's automatic import settings, verify the route and approve it again",
    ),
    (
        r"destination|folder names|local folder access|library settings|Publication is paused",
        "destination",
        "library",
        "Check the library destination settings and folder access, then use Recheck",
    ),
    (
        r"requester|requesting account|request was withdrawn|no longer missing|"
        r"no longer has access|No authorized|outside the reviewed transfer scope|import access",
        "request-changed",
        "library",
        "Check the request and the requester's library access, then use Recheck",
    ),
    (
        r"paused for recovery",
        "recovery-paused",
        "library",
        "Finish the library recovery, then use Recheck",
    ),
)


def _sentence(value: str) -> str:
    return value.strip().rstrip(".;").strip()


def _first_clause(reason: str) -> str:
    """Text up to the first ";" or ". " outside brackets.

    Details in brackets keep their own punctuation, e.g. a file named
    "The Island of Dr. Moreau.epub" is not cut at "Dr.".
    """
    depth = 0
    for index, character in enumerate(reason):
        if character in "([":
            depth += 1
        elif character in ")]":
            depth = max(depth - 1, 0)
        elif depth == 0 and (
            character == ";" or (character == "." and reason[index + 1 : index + 2].isspace())
        ):
            return reason[:index]
    return reason


def explain(
    reason: str,
    *,
    details: dict[str, Any] | None = None,
    stage: str | None = None,
    code: str | None = None,
    fix: str | None = None,
) -> dict[str, Any]:
    """The structured record for one hold reason."""
    reason = _sentence(reason or "The automatic import stopped without a recorded reason")
    rule = next((rule for rule in RULES if re.search(rule[0], reason, re.I)), None)
    found_code, found_stage, found_fix = rule[1:] if rule else ("needs-review", "import", _REVIEW)
    # Older messages carry their own advice after ";" ("…; review download"). The fact
    # comes first; the advice is replaced by the rule's specific fix.
    fact = _sentence(_first_clause(reason)) or reason
    record = {
        "stage": stage or found_stage,
        "code": code or found_code,
        "reason": fact,
        "fix": _sentence(fix or found_fix),
        "details": details or {},
    }
    assert record["stage"] in STAGES, record["stage"]
    return record


def with_detail(record: dict[str, Any], text: str, **details: Any) -> dict[str, Any]:
    """Add the actual names, files or values to the reason."""
    text = _sentence(text)
    return {
        **record,
        # T38: the plain sentence keeps the reason without the names
        # and values; those stay in the record (Details) and the log.
        "summary": record.get("summary") or record["reason"],
        "reason": f"{record['reason']} ({text})" if text else record["reason"],
        "details": {**record.get("details", {}), **details},
    }


# Holds written by 0.9.3 or later carry this mark; older holds are rechecked once.
HOLD_RULES = "0.9.3"


def apply(row, record: dict[str, Any]) -> str:
    """Hold an automatic import with its structured reason."""
    row.state = "held"
    row.evidence = {**(row.evidence or {}), "hold": record, "hold_rules": HOLD_RULES}
    row.message = message(record)
    return row.message


def message(record: dict[str, Any], limit: int = MESSAGE_LIMIT) -> str:
    """One plain sentence (Dec 9; T38): what stopped it and what to do. The exact
    names, files and values are in the record's reason and details (shown under Details)."""
    reason = _sentence(record.get("summary") or record["reason"])
    fix = _sentence(record["fix"])
    fix = fix[:1].lower() + fix[1:] if fix[:2] != fix[:2].upper() else fix
    text = f"Stopped at {record['stage']}: {reason}; {fix}."
    # Inner full stops ("Dr. Moreau") would read as two sentences; keep them out.
    text = (
        re.sub(
            r"(?<![A-Z][a-z])(?<!\b[A-Z])(?<=\w{3})\.\s+([A-Z])(?=[a-z])",
            lambda m: "; " + m.group(1).lower(),
            text[:-1],
        )
        + "."
    )
    return text if len(text) <= limit else text[: limit - 2].rstrip(" ,;") + "…"


def file_list(paths, limit: int = 5) -> str:
    paths = [str(path) for path in paths]
    shown = ", ".join(paths[:limit])
    return shown + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def error_summary(error: BaseException, limit: int = 300) -> str:
    text = " ".join(str(error).split()) or type(error).__name__
    text = f"{type(error).__name__}: {text}"
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def remember_error(operation_id, error: BaseException) -> None:
    """Keep the last unexpected job error so a later "retries stopped" hold can show it."""
    from app.db.models import Operation
    from app.db.session import session_factory

    try:
        async with session_factory()() as db, db.begin():
            operation = await db.get(Operation, operation_id, with_for_update=True)
            if operation:
                operation.payload = {
                    **(operation.payload or {}),
                    "last_error": error_summary(error),
                }
    except Exception:  # noqa: BLE001 - never hide the job's own error
        pass


async def notify_held(db, row) -> None:
    """One "Held for review" notification per automatic import hold (0.9.3 step 6).

    Sent to the administrator who approved automatic import, who is the one who can act.
    The operations behind the hold (the automatic job, its catalog lookup and its file
    inspection) no longer notify on their own (see ``quiet_operation``), so one hold
    sends one notification. A new hold after Recheck is a new state and notifies again.
    """
    from uuid import UUID

    from app.db.models import (
        AcquisitionSelection,
        AutomaticImportPolicy,
        DownloadAttempt,
        Work,
    )
    from app.notifications.events import EVENTS, record_event

    await quiet_operation(db, row.operation_id)
    evidence = row.evidence or {}
    if evidence.get("quiet_recheck"):
        # Re-held by a recheck on deploy: that hold was already notified. The per-build
        # recheck keeps the earlier reason; a changed reason notifies (2026-12-11).
        row.evidence = {
            k: v for k, v in evidence.items() if k not in {"quiet_recheck", "quiet_previous"}
        }
        previous = evidence.get("quiet_previous")
        current = evidence.get("hold") or explain(row.message)
        # The same reason stored under the application's earlier name is not a change.
        if previous is None or (previous["code"], current_name(previous["reason"])) == (
            current["code"],
            current_name(current["reason"]),
        ):
            return
    policy = await db.get(AutomaticImportPolicy, row.policy_id)
    if not policy or not policy.approved_by:
        return
    count = int((row.evidence or {}).get("hold_count", 0)) + 1
    row.evidence = {**(row.evidence or {}), "hold_count": count}
    title = None
    attempt = await db.get(DownloadAttempt, row.attempt_id)
    selection = await db.get(AcquisitionSelection, attempt.selection_id) if attempt else None
    if selection and selection.frozen.get("origin_work_id"):
        work = await db.get(Work, UUID(selection.frozen["origin_work_id"]))
        title = work.title if work else None
    record = (row.evidence or {}).get("hold") or explain(row.message)
    text = message(record, limit=500 - len(title or "") - 2)
    await record_event(
        db,
        key=f"automatic-held:{row.id}:{count}",
        event_type="operation.held",
        owner_id=policy.approved_by,
        subject_id=row.id,
        title=EVENTS["operation.held"],
        message=f"{title}: {text}" if title else text,
        path=(
            f"/organization/inspections?inspection={row.inspection_id}"
            if row.inspection_id
            else "/requests"
        ),
    )


async def quiet_operation(db, operation_id) -> None:
    """Stop an operation behind an automatic import hold from notifying on its own.

    The database trigger (migration 0062) notifies once per operation and kind, keyed
    "operations:<id>:<kind>". Taking those keys first with events marked as already
    routed means nothing is delivered for them; the hold's own notification says it all.
    No schema change: an official v0.3.9 image can still run on this database.
    """
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy.dialects.postgresql import insert

    from app.db.models import NotificationEvent, Operation

    operation = await db.get(Operation, operation_id) if operation_id else None
    if not operation:
        return
    for kind in ("operation.failed", "operation.held"):
        await db.execute(
            insert(NotificationEvent)
            .values(
                id=uuid4(),
                key=f"operations:{operation.id}:{kind}",
                event_type=kind,
                owner_id=operation.owner_id,
                subject_id=operation.id,
                payload={
                    "title": "BiblioHound notification",
                    "message": "Covered by the automatic import hold notification",
                    "path": "/requests",
                },
                routed_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=[NotificationEvent.key])
        )


async def quiet_automatic_inspection(db, inspection_id, operation_id) -> None:
    """An inspection run for an automatic import is reported by the import's hold."""
    from sqlalchemy import exists, or_, select

    from app.db.models import AutomaticImport, AutomaticImportContinuation

    if await db.scalar(
        select(
            or_(
                exists().where(AutomaticImport.inspection_id == inspection_id),
                exists().where(AutomaticImportContinuation.inspection_id == inspection_id),
            )
        )
    ):
        await quiet_operation(db, operation_id)
