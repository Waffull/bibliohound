"""Durable opt-in continuation through the shared reviewed importer."""

import logging
import re
from collections import Counter
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from uuid import UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import or_, select, text

from app.config import get_settings
from app.db.models import (
    AcquisitionSelection,
    AutomaticImport,
    AutomaticImportContinuation,
    AutomaticImportPolicy,
    DownloadAttempt,
    DownloadInspection,
    FrozenImportPlan,
    ImportDestination,
    ImportEntry,
    Operation,
    User,
    Version,
)
from app.db.session import session_factory
from app.domain import download_memberships, download_reviews
from app.domain.acquisition import RequestSpec, assess
from app.domain.catalog_titles import names_one_part, parse_title_labels
from app.domain.operations import transaction_lock
from app.domain.work_graph import canonical_work
from app.importing import hold_reasons
from app.importing.destination_view import view as destination_view
from app.importing.extra_files import is_extra
from app.importing.grouping import current_grouping, latest_grouping
from app.importing.matching import match_group
from app.importing.naming import fingerprint
from app.importing.planning import FreezeInput, GroupSelection, freeze_plan
from app.importing.route_evidence import approved
from app.importing.settings import current_profile
from app.importing.starting import DestinationChoice, ImportInput, start_import
from app.jobs.queue import enqueue

# This is a negative signal, never a positive proof of a book's identity.
PARTIAL = re.compile(r"\b(?:sample|excerpt|preview|incomplete|truncated)\d*\b", re.I)


# T42: a read-only preview (``import_step.preview``) checks a held
# entry as the route-hold pass leaves it: that pass first carries the policy generation to
# the automatic import (``route_holds.release``). Live code never sets this.
SIMULATED_GENERATION: ContextVar[dict | None] = ContextVar("simulated_generation", default=None)


async def check_policy(db, row, *, lock=False):
    policy = await db.get(
        AutomaticImportPolicy,
        row.policy_id,
        with_for_update={"read": True} if lock else None,
        populate_existing=True,
    )
    approver = await db.get(User, policy.approved_by, populate_existing=True)
    if (
        get_settings().recovery_mode
        or not policy.enabled
        or policy.generation
        != (SIMULATED_GENERATION.get() or {}).get(getattr(row, "id", None), row.policy_generation)
        or not approver
        or not approver.active
        or approver.role != "admin"
    ):
        raise HTTPException(409, "Automatic import approval changed; review this import")
    destination = await db.get(ImportDestination, policy.destination_id, populate_existing=True)
    current = await destination_view(db, destination)
    if (
        not current.publication_available
        or current.revision != policy.configuration["destination_revision"]
        or not current.probe
        or not approved(policy.configuration, current.probe)
    ):
        raise HTTPException(409, "Automatic import route needs verification and renewed approval")
    if getattr(row, "attempt_id", None):
        from app.domain.acquisition_selection import verified_probe
        from app.importing.destinations import destination_configuration

        attempt = await db.get(DownloadAttempt, row.attempt_id)
        selection = await db.get(AcquisitionSelection, attempt.selection_id)
        mapping = selection.frozen["mapping"]
        if not approved(policy.configuration, current.probe, mapping) or not await verified_probe(
            db,
            destination,
            await destination_configuration(db, destination),
            mapping,
            require_enabled=False,
        ):
            raise HTTPException(
                409, "Verify this client's download folder for the library before importing"
            )
    return policy, approver, destination, current


async def publication_authority(db, run_id, *, version=None, destination_id=None, lock=False):
    row = await db.scalar(select(AutomaticImport).where(AutomaticImport.import_run_id == run_id))
    if not row:
        row = await db.scalar(
            select(AutomaticImportContinuation).where(
                AutomaticImportContinuation.import_run_id == run_id
            )
        )
    if row:
        await check_policy(db, row, lock=lock)
        members = await download_memberships.for_attempt(db, row.attempt_id)
        if isinstance(row, AutomaticImportContinuation):
            members = [
                item for item in members if str(item.id) in row.evidence["authorized_selection_ids"]
            ]
        await download_reviews.validate_shared_inspection(
            db,
            await db.get(DownloadAttempt, row.attempt_id),
            members,
            destination_id=destination_id,
            version=version,
            group=None,
            lock=lock,
            publication=True,
        )


async def schedule(db, attempt, selection):
    policy = await db.scalar(
        select(AutomaticImportPolicy).where(
            AutomaticImportPolicy.destination_id == selection.destination_id,
            AutomaticImportPolicy.enabled.is_(True),
        )
    )
    if not policy:
        return False
    approval = (selection.frozen.get("automatic_selection") or {}).get("dispatch_approval")
    if approval and (
        approval["policy_id"] != str(policy.id)
        or approval["policy_generation"] != policy.generation
        or approval["approved_by"] != str(policy.approved_by)
    ):
        # A new approval cannot silently replace the one frozen before download.
        # Completed files still reach the ordinary, permission-scoped review path.
        return False
    if await db.scalar(select(AutomaticImport.id).where(AutomaticImport.attempt_id == attempt.id)):
        return True
    operation = Operation(
        owner_id=policy.approved_by,
        kind="organization.automatic",
        idempotency_key=f"automatic-import:{attempt.id}",
        payload={"attempt_id": str(attempt.id)},
    )
    db.add(operation)
    await db.flush()
    row = AutomaticImport(
        attempt_id=attempt.id,
        policy_id=policy.id,
        policy_generation=policy.generation,
        operation_id=operation.id,
    )
    db.add(row)
    await db.flush()
    operation.job_id = await enqueue(db, "organization.automatic", automatic_id=str(row.id))
    attempt.message = "Download complete; checking automatic import eligibility"
    (await db.get(Operation, attempt.operation_id)).message = attempt.message
    return True


QUIET_KEYS = ("quiet_recheck", "quiet_previous")

logger = logging.getLogger(__name__)


class HoldNotRecheckable(Exception):
    """A held import whose approval or review is no longer valid (domain error).

    Worker code raises this, never ``HTTPException`` (2026-12-12). The API answers
    it with the status and text of the check that failed (``main.py``), so the manual
    Recheck still shows the review's own 409.
    """

    def __init__(self, detail, status_code=409):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


async def _still_valid(db, row, inspection):
    """Upstream's approval and review checks, with their errors as ``HoldNotRecheckable``."""
    try:
        await check_policy(db, row)
        if inspection is not None:
            await download_reviews.validate_inspection(db, inspection.id)
    except HTTPException as error:
        raise HoldNotRecheckable(str(error.detail), error.status_code) from error


async def retry_held(db, attempt, *, reinspect=False, keep_quiet=False):
    """Recheck a held automatic import (the Recheck button and the deploy rechecks).

    ``reinspect`` re-reads the files with this build's inspector even when the stored
    inspection found a group (never under a saved grouping or frozen plan).
    ``keep_quiet``: a deploy recheck keeps its no-repeat-notification mark; a manual
    Recheck clears it, so its new hold notifies.
    """
    row = await db.scalar(select(AutomaticImport).where(AutomaticImport.attempt_id == attempt.id))
    if not row:
        return
    await transaction_lock(db, f"automatic-import:{row.id}")
    await db.refresh(row)
    if not keep_quiet and any(key in (row.evidence or {}) for key in QUIET_KEYS):
        row.evidence = {k: v for k, v in row.evidence.items() if k not in QUIET_KEYS}
    if row.state == "held" and row.import_run_id and row.evidence.get("entry_hold"):
        # Held after the importer started (copy, publication or library step).
        from app.importing import entry_holds

        return await entry_holds.recheck(db, row)
    if row.state != "held" or row.import_run_id or row.evidence.get("release_rejection"):
        return
    if not row.inspection_id:
        await _still_valid(db, row, None)
    else:
        await transaction_lock(db, f"inspection-plan:{row.inspection_id}")
        inspection = await db.get(DownloadInspection, row.inspection_id)
        if inspection.state != "ready":
            await _still_valid(db, row, None)
            return
        await _still_valid(db, row, inspection)
        if await download_reviews.has_imports(db, inspection.id):
            return
        # Re-run a failed byte inspection after a parser fix. Reusing the old
        # empty grouping would strand a valid, already-downloaded book forever.
        # Never replace evidence underneath a saved grouping or frozen plan.
        snapshot = inspection.snapshot or {}
        from app.importing import missing_files

        if (
            # Files that are gone cannot be read again: keep the stored inspection, so the
            # decision runs on it and a would-import is searched for again (item 3).
            missing_files.source_state(snapshot) != missing_files.MISSING
            and (
                reinspect
                or (
                    not snapshot.get("groups")
                    and any(
                        file.get("state") == "held" and not is_extra(file["path"])
                        for file in snapshot.get("files", [])
                    )
                )
            )
            and not await latest_grouping(db, inspection.id)
            and not await db.scalar(
                select(FrozenImportPlan.id)
                .where(FrozenImportPlan.inspection_id == inspection.id)
                .limit(1)
            )
        ):
            inspection.state = "queued"
            inspection.message = "Rechecking downloaded file contents"
            inspection_operation = await db.get(Operation, inspection.operation_id)
            inspection_operation.status = "queued"
            inspection_operation.message = inspection.message
            inspection_operation.job_id = await enqueue(
                db, "organization.inspect", operation_id=str(inspection_operation.id)
            )
    row.state = "inspecting" if row.inspection_id else "queued"
    row.message = "Rechecking completed files for import"
    operation = await db.get(Operation, row.operation_id)
    operation.status, operation.message = "queued", row.message
    operation.job_id = await enqueue(db, "organization.automatic", automatic_id=str(row.id))
    return True


async def _isolated(db, row, step, work):
    """Run one hold's step in a savepoint; a failure never fails the scheduler.
    The hold's changes are rolled back and the error is returned so the caller
    can mark the hold, which keeps it from being retried (and logged) again this build."""
    try:
        async with db.begin_nested():
            await work()
    except Exception as error:  # one bad hold must never stop the download scheduler
        logger.warning(
            "%s skipped held automatic import %s (attempt %s)",
            step,
            row.id,
            row.attempt_id,
            exc_info=True,
        )
        await db.refresh(row)
        return f"{type(error).__name__}: {error}"[:300]
    return None


OLD_ENCRYPTION_REASON = "EPUB declares unsupported encrypted resources"
FONT_RECHECK = "0.9.3-test.5"


async def recheck_font_obfuscation(db, limit=20):
    """0.9.3-test.5, once on deploy: holds for "unsupported encrypted resources" are
    re-inspected with the font-obfuscation rule. Fonts only: it imports. Real DRM: it
    holds again with the plain DRM reason and no second notification."""
    rows = list(
        await db.scalars(
            select(AutomaticImport)
            .where(
                AutomaticImport.state == "held",
                AutomaticImport.import_run_id.is_(None),
                AutomaticImport.message.contains(OLD_ENCRYPTION_REASON),
                ~AutomaticImport.evidence.has_key("font_recheck"),
            )
            .order_by(AutomaticImport.created_at, AutomaticImport.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for row in rows:

        async def work(row=row):
            row.evidence = {
                **(row.evidence or {}),
                "font_recheck": FONT_RECHECK,
                "quiet_recheck": True,
            }
            attempt = await db.get(DownloadAttempt, row.attempt_id)
            if not attempt or not await retry_held(db, attempt, keep_quiet=True):
                row.evidence = {k: v for k, v in row.evidence.items() if k != "quiet_recheck"}

        if await _isolated(db, row, "Font recheck", work):
            row.evidence = {**(row.evidence or {}), "font_recheck": FONT_RECHECK}


BUILD_RECHECK_MESSAGE = "Rechecking held files for import with this build's rules"


async def reassigned_review(db, row):
    """The current administrator review's inspection, when this hold's review was reassigned
    and that review has not been worked on yet; otherwise None. Reads only.

    Live (We Are Legion, 2026-12-12): an administrator opened a review for a held download,
    which gives the download a new inspection and retires the hold's own; the hold can then
    never be rechecked. Books are handled automatically, so a build that
    can import it does, on the review's current files. Not when the review already has a
    saved grouping, frozen plan or import (the administrator is working on it), or when
    another automatic import already holds that inspection. A failed review inspection
    counts: the recheck inspects the files again.
    """
    if not row.inspection_id:
        return None
    own = await download_reviews.for_inspection(db, row.inspection_id)
    if not own or own.active:
        return None
    attempt = await db.get(DownloadAttempt, row.attempt_id)
    current = await download_reviews.assignment(db, row.attempt_id)
    if (
        not attempt
        or not current
        or current.inspection_id != attempt.inspection_id
        or current.inspection_id == row.inspection_id
    ):
        return None
    inspection = await db.get(DownloadInspection, current.inspection_id)
    if (
        not inspection
        or inspection.state not in {"ready", "failed"}
        or await db.scalar(
            select(AutomaticImport.id).where(AutomaticImport.inspection_id == inspection.id)
        )
        or await download_reviews.has_imports(db, inspection.id)
        or await latest_grouping(db, inspection.id)
        or await db.scalar(
            select(FrozenImportPlan.id)
            .where(FrozenImportPlan.inspection_id == inspection.id)
            .limit(1)
        )
    ):
        return None
    return inspection


async def _follow_review(db, row, followed):
    """Point a hold whose review was reassigned at that review's current files.

    The approver's own review is used as it is. Another administrator's review is taken
    back by the automatic import exactly as it claims every new download (a fresh review
    and inspection under the approver), because plans are frozen as the inspection's
    owner. A failed review inspection is claimed again too, which inspects anew.
    """
    _, approver, _, _ = await check_policy(db, row)
    handoff = await download_reviews.for_inspection(db, followed.id)
    reclaim = followed.state != "ready" or handoff.reviewer_id != approver.id
    row.evidence = {
        **row.evidence,
        "followed_review": {
            "from_inspection": str(row.inspection_id),
            "to_inspection": None if reclaim else str(followed.id),
        },
    }
    # Without an inspection, the automatic import claims the review as the approver.
    row.inspection_id = None if reclaim else followed.id
    await db.flush()


async def build_recheck_skip(db, row):
    """Why the per-build recheck leaves this hold as it is, or None to recheck it.

    Reads only, raises nothing for a hold it cannot recheck: the replay
    (``fork/tools/replay_imports.py``) runs this same function read-only, so a hold the
    live recheck would trip over shows in the replay before deploy. Left as they are: holds
    that started an import, were rejected as a release, whose files are not ready or were
    already imported, that have a saved grouping or frozen plan (left for review), or whose
    approval or review is no longer valid (for example, the review was reassigned).
    """
    if row.state != "held" or row.import_run_id:
        return "not a hold before the importer started"
    if (row.evidence or {}).get("release_rejection"):
        return "release rejected; a replacement is searched"
    inspection = None
    if row.inspection_id:
        inspection = await reassigned_review(db, row) or await db.get(
            DownloadInspection, row.inspection_id
        )
        if inspection.state != "ready":
            return "file inspection not ready"
        if await download_reviews.has_imports(db, inspection.id):
            return "files already imported"
        if await latest_grouping(db, inspection.id) or await db.scalar(
            select(FrozenImportPlan.id)
            .where(FrozenImportPlan.inspection_id == inspection.id)
            .limit(1)
        ):
            return "saved grouping or frozen plan; left for review"
    try:
        await _still_valid(db, row, inspection)
    except HoldNotRecheckable as error:
        return f"approval or review no longer valid: {error.detail}"
    return None


async def recheck_for_build(db, limit=20):
    """Once per deployed build, held imports are re-decided with this build's rules.

    2026-12-11: no manual step; files are re-inspected; holds that come back with
    the same reason send no second notification, a changed reason notifies. Only holds
    that never started an import, were not rejected as a release, whose files were not
    already imported, and have no saved grouping or frozen plan (those are left for
    review, exactly as the one-time 0.9.3 retry leaves them). Each hold is marked with
    the build, so a hold is rechecked once per build however often this runs.
    """
    build = get_settings().build_version
    if not build:
        return
    marked = AutomaticImport.evidence["build_recheck"].astext
    rows = list(
        await db.scalars(
            select(AutomaticImport)
            .where(
                AutomaticImport.state == "held",
                AutomaticImport.import_run_id.is_(None),
                or_(~AutomaticImport.evidence.has_key("build_recheck"), marked != build),
            )
            .order_by(AutomaticImport.created_at, AutomaticImport.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for row in rows:
        await transaction_lock(db, f"automatic-import:{row.id}")
        skipped = None

        async def work(row=row):
            nonlocal skipped
            evidence = {
                key: value
                for key, value in (row.evidence or {}).items()
                if key != "build_recheck_skipped"
            }
            row.evidence = {**evidence, "build_recheck": build}
            if skipped := await build_recheck_skip(db, row):
                return
            if followed := await reassigned_review(db, row):
                await _follow_review(db, row, followed)
            previous = evidence.get("hold") or hold_reasons.explain(row.message)
            row.evidence = {
                **row.evidence,
                "quiet_recheck": True,
                "quiet_previous": {"code": previous["code"], "reason": previous["reason"]},
            }
            attempt = await db.get(DownloadAttempt, row.attempt_id)
            if not attempt or not await retry_held(db, attempt, reinspect=True, keep_quiet=True):
                row.evidence = {k: v for k, v in row.evidence.items() if k not in QUIET_KEYS}
                return
            row.message = BUILD_RECHECK_MESSAGE
            operation = await db.get(Operation, row.operation_id)
            operation.message = row.message

        if error := await _isolated(db, row, "Per-build recheck", work):
            skipped = f"error: {error}"
        if skipped:
            # Left exactly as it was, with no notification; marked done for this build.
            row.evidence = {
                **{k: v for k, v in (row.evidence or {}).items() if k not in QUIET_KEYS},
                "build_recheck": build,
                "build_recheck_skipped": skipped,
            }
    await recheck_import_steps_for_build(db, build, limit)


async def recheck_import_steps_for_build(db, build, limit=20):
    """Once per deployed build, imports held at the import step are retried (T15-1).

    2026-12-16: three imports the replay passed, and a fresh re-search download,
    stopped at the import step and nothing ever tried them again: the per-build recheck
    left every hold that had started an import alone, so only an admin Recheck could move
    them. Now each such hold is retried once per build, exactly as that Recheck does
    (``entry_holds.recheck``: the held entries' frozen publication plans are queued again
    under this build's rules). A hold that comes back with the same reason sends no second
    notification; one that cannot be retried as frozen is left as it is and marked.
    """
    from app.importing import entry_holds

    marked = AutomaticImport.evidence["build_recheck"].astext
    rows = list(
        await db.scalars(
            select(AutomaticImport)
            .where(
                AutomaticImport.state == "held",
                AutomaticImport.import_run_id.is_not(None),
                AutomaticImport.evidence.has_key("entry_hold"),
                or_(~AutomaticImport.evidence.has_key("build_recheck"), marked != build),
            )
            .order_by(AutomaticImport.created_at, AutomaticImport.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for row in rows:
        await transaction_lock(db, f"automatic-import:{row.id}")
        skipped = None

        async def work(row=row):
            nonlocal skipped
            messages = set(
                await db.scalars(
                    select(ImportEntry.message).where(
                        ImportEntry.run_id == row.import_run_id, ImportEntry.state == "held"
                    )
                )
            )
            if messages and messages <= set(entry_holds.DESTINATION_TAKEN):
                # A taken library folder is resolved by the destination check (T17-1);
                # publishing again would only hold at the same check.
                skipped = "the library folder is taken; the destination check resolves it"
                return
            evidence = {
                key: value
                for key, value in (row.evidence or {}).items()
                if key != "build_recheck_skipped"
            }
            previous = evidence.get("hold") or hold_reasons.explain(row.message)
            row.evidence = {
                **evidence,
                "build_recheck": build,
                "quiet_recheck": True,
                "quiet_previous": {"code": previous["code"], "reason": previous["reason"]},
            }
            if not await entry_holds.recheck(db, row):
                skipped = "the held import step cannot be retried as frozen"
                row.evidence = {k: v for k, v in row.evidence.items() if k not in QUIET_KEYS}

        if error := await _isolated(db, row, "Per-build import step recheck", work):
            skipped = f"error: {error}"
        if skipped:
            row.evidence = {
                **{k: v for k, v in (row.evidence or {}).items() if k not in QUIET_KEYS},
                "build_recheck": build,
                "build_recheck_skipped": skipped,
            }


DEAD_HOLD_CHECK_EVERY = timedelta(hours=1)


async def _member_satisfied(db, member):
    """The request behind this download has its book in the library (inventory: present)."""
    try:
        owner, intent, _ = await download_reviews.requester_authority(db, member)
    except HTTPException:
        return False
    outcomes = await assess(
        db, owner, intent.work_id, RequestSpec.model_validate(intent.specification)
    )
    states = [item["state"] for item in outcomes if item["slot"] == member.frozen["slot"]]
    return bool(states) and all(state == "satisfied" for state in states)


async def _held_entries_in_library(db, row):
    from app.importing.imported_copies import already_in_library

    held = list(
        await db.scalars(
            select(ImportEntry).where(
                ImportEntry.run_id == row.import_run_id, ImportEntry.state == "held"
            )
        )
    )
    libraries = [await already_in_library(db, entry) for entry in held]
    if held and all(libraries):
        return (
            "already-in-library",
            f"Another import already put this edition in {libraries[0]}",
        )
    return None


async def dead_hold_reason(db, row):
    """Why a held automatic import has nothing left to do, or None.

    Library-confirmed only (2026-12-11): the files were imported and the library
    confirmed them, or every request behind the download has the book in the library.
    """
    from app.db.models import ImportRun

    if row.import_run_id:
        # T16-1 (2026-12-17): a second import of an edition another import already
        # put in the library (live: The Correspondent, Morning Star, We Are Legion).
        if found := await _held_entries_in_library(db, row):
            return found
    elif row.inspection_id and await db.scalar(
        select(ImportEntry.id)
        .join(ImportRun, ImportRun.id == ImportEntry.run_id)
        .join(FrozenImportPlan, FrozenImportPlan.id == ImportRun.plan_id)
        .where(
            FrozenImportPlan.inspection_id == row.inspection_id,
            ImportEntry.state == "confirmed",
        )
        .limit(1)
    ):
        return (
            "already-imported",
            "These files were already imported and the library confirmed them",
        )
    members = await download_memberships.for_attempt(db, row.attempt_id)
    if members and all([await _member_satisfied(db, member) for member in members]):
        return "in-library", "The requested book is already in the library"
    return None


async def close_dead_holds(db, limit=20):
    """Close holds with nothing left to do, quietly (2026-12-11).

    Same finished state as ``entry_holds.settle`` (automatic_imports has no "complete"
    state without a migration): "importing" with a finished mark and a completed
    operation. No notification. Each hold is looked at once an hour at most.
    """
    now = datetime.now(UTC)
    checked = AutomaticImport.evidence["dead_hold_checked"].astext
    rows = list(
        await db.scalars(
            select(AutomaticImport)
            .where(
                AutomaticImport.state == "held",
                or_(
                    AutomaticImport.import_run_id.is_(None),
                    AutomaticImport.evidence.has_key("entry_hold"),
                ),
                or_(
                    ~AutomaticImport.evidence.has_key("dead_hold_checked"),
                    checked < (now - DEAD_HOLD_CHECK_EVERY).isoformat(),
                ),
            )
            .order_by(AutomaticImport.created_at, AutomaticImport.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    build = get_settings().build_version or "-"
    for row in rows:
        await transaction_lock(db, f"automatic-import:{row.id}")
        found = None

        async def work(row=row):
            nonlocal found
            found = await dead_hold_reason(db, row)

        evidence = row.evidence or {}
        if evidence.get("dead_hold_error") == build:
            found = None  # failed once on this build: looked at again on the next build
        elif await _isolated(db, row, "Dead-hold closer", work):
            evidence = {**(row.evidence or {}), "dead_hold_error": build}
            found = None
        row.evidence = {**evidence, "dead_hold_checked": now.isoformat()}
        if not found:
            continue
        code, text = found
        message = f"Closed: {text}"
        if row.import_run_id:
            await _skip_held_entries(db, row, text)
        row.state, row.message = "importing", message
        row.evidence = {
            **{
                key: value
                for key, value in row.evidence.items()
                if key not in {"hold", "entry_hold", *QUIET_KEYS}
            },
            "finished": now.isoformat(),
            "closed_dead_hold": code,
        }
        operation = await db.get(Operation, row.operation_id)
        if operation:
            operation.status, operation.message = "completed", message


async def _skip_held_entries(db, row, text):
    """The held entries of a closed import are not imported: the book is already there."""
    for entry in await db.scalars(
        select(ImportEntry)
        .where(ImportEntry.run_id == row.import_run_id, ImportEntry.state == "held")
        .with_for_update()
    ):
        entry.state, entry.message, entry.reserved = "skipped", text[:500], False
        if entry.operation_id and (step := await db.get(Operation, entry.operation_id)):
            step.status, step.message = "completed", text[:500]


ONE_TIME_RETRY_MESSAGE = "Rechecking completed files for import with the 0.9.3 matching rules"


async def retry_held_once(db, limit=20):
    """0.9.3 one-time retry: an automatic import held before 0.9.3 is rechecked once.

    Runs by itself from the download scheduler after deploy, no manual step and no
    schema change. Holds written by 0.9.3 carry ``hold_rules``; older holds do not. Each
    old hold is rechecked once with the new rules: it imports, or it holds again with a
    structured reason and one notification. Holds that already started an import, were
    rejected as a release, or whose file inspection is not ready are left for review.
    """
    rows = list(
        await db.scalars(
            select(AutomaticImport)
            .where(
                AutomaticImport.state == "held",
                ~AutomaticImport.evidence.has_key("hold_rules"),
                ~AutomaticImport.evidence.has_key("one_time_retry"),
            )
            .order_by(AutomaticImport.created_at, AutomaticImport.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for row in rows:
        await transaction_lock(db, f"automatic-import:{row.id}")
        eligible = not row.import_run_id and not (row.evidence or {}).get("release_rejection")
        if eligible and row.inspection_id:
            inspection = await db.get(DownloadInspection, row.inspection_id)
            eligible = inspection.state == "ready" and not await download_reviews.has_imports(
                db, inspection.id
            )
        row.evidence = {
            **(row.evidence or {}),
            "one_time_retry": hold_reasons.HOLD_RULES if eligible else "left-for-review",
        }
        if not eligible:
            continue
        row.state = "inspecting" if row.inspection_id else "queued"
        row.message = ONE_TIME_RETRY_MESSAGE
        operation = await db.get(Operation, row.operation_id)
        operation.status, operation.message = "queued", row.message
        operation.job_id = await enqueue(db, "organization.automatic", automatic_id=str(row.id))


async def continue_inspection(db, inspection_id):
    row = await db.scalar(
        select(AutomaticImport).where(
            AutomaticImport.inspection_id == inspection_id, AutomaticImport.state == "inspecting"
        )
    )
    if row:
        operation = await db.get(Operation, row.operation_id)
        operation.job_id = await enqueue(db, "organization.automatic", automatic_id=str(row.id))


async def recover(db, identifier):
    """Repair missing continuations without resetting an exhausted retry budget."""
    await transaction_lock(db, f"automatic-import:{identifier}")
    row = await db.get(AutomaticImport, identifier, populate_existing=True)
    if not row or row.state not in {"queued", "inspecting"}:
        return
    from app.importing.catalog_resolution import pending

    if await pending(db, row):
        return
    operation = await db.get(Operation, row.operation_id, populate_existing=True)

    async def status(job_id):
        return await db.scalar(
            text("SELECT status::text FROM book_queue.procrastinate_jobs WHERE id=:id"),
            {"id": job_id},
        )

    job_status = await status(operation.job_id)
    if job_status in {"todo", "doing"}:
        return
    record = None
    if job_status in {"failed", "aborted"}:
        last = _last_error(operation)
        record = hold_reasons.with_detail(
            hold_reasons.explain("Automatic import retries stopped"),
            f"last error: {last}",
            last_error=last,
        )
    elif row.inspection_id:
        inspection = await db.get(DownloadInspection, row.inspection_id)
        if inspection.state not in {"ready", "failed"}:
            inspection_operation = await db.get(Operation, inspection.operation_id)
            if await status(inspection_operation.job_id) not in {"failed", "aborted"}:
                return
            last = _last_error(inspection_operation)
            record = hold_reasons.with_detail(
                hold_reasons.explain("File inspection retries stopped"),
                f"last error: {last}",
                last_error=last,
            )
            reason = hold_reasons.message(record)
            await hold_reasons.quiet_operation(db, inspection_operation.id)
            inspection.state, inspection.message = "failed", reason
            inspection_operation.status, inspection_operation.message = "failed", reason
    if record:
        reason = hold_reasons.apply(row, record)
        await hold_reasons.notify_held(db, row)
        operation.status, operation.message = "failed", reason
        return
    operation.job_id = await enqueue(db, "organization.automatic", automatic_id=str(row.id))


def manifest_matches(selection, inspection):
    descriptor = selection.frozen["descriptor"]
    if descriptor.get("protocol") == "nzb":
        # NZB subjects and encoded segment sizes describe transfer articles,
        # not the renamed/repaired/extracted media. The associated client's
        # completed output path scopes this inspection; the shared importer
        # validates its actual files, identity and completeness below.
        return
    file_scope = inspection.snapshot.get("source_kind") == "file"
    expected = {}
    for item in descriptor["files"]:
        if (
            selection.frozen.get("selected_paths")
            and item["path"] not in selection.frozen["selected_paths"]
        ):
            continue
        path = PurePosixPath(item["path"])
        relative = str(path if file_scope else path.relative_to(descriptor["name"]))
        expected[relative] = item["size_bytes"]
    actual = {file["path"]: file["identity"]["size"] for file in inspection.snapshot["files"]}
    if actual != expected:
        raise HTTPException(
            409, "Inspected files differ from the completed release; review its contents"
        )


def selected_audio_reason(group, omitted_audio_paths):
    """A completed selection does not establish completeness of a recording."""

    def recording_folder(path):
        parent = PurePosixPath(path).parent
        while re.fullmatch(r"(?:cd|disc|disk)[ _-]*\d+", parent.name, re.I):
            parent = parent.parent
        return parent

    paths = {file.path for file in group.files}
    folders = {recording_folder(path) for path in paths}
    omitted = {path for path in omitted_audio_paths if recording_folder(path) in folders}
    if not omitted:
        return None
    # Flat author packs often contain one named M4B per book. They retain the
    # existing whole-container heuristic; numbered files and parts do not.
    from app.domain.title_matching import compatible_title

    title = getattr(group, "title", None)
    single = PurePosixPath(next(iter(paths))) if len(paths) == 1 else None
    if (
        single
        and single.suffix.lower() == ".m4b"
        and title
        and compatible_title(single.stem, title)
        and not parse_title_labels(single.stem).part
        and all(
            PurePosixPath(path).suffix.lower() == ".m4b"
            and not re.fullmatch(r"(?:track[ _-]*)?\d{1,3}", PurePosixPath(path).stem, re.I)
            and not parse_title_labels(PurePosixPath(path).stem).part
            and not compatible_title(PurePosixPath(path).stem, title)
            for path in omitted
        )
    ):
        return None
    return "Audio files from this recording were omitted; review completeness before importing"


def content_reason(group, files, release, *, omitted_audio_paths=None):
    """Bounded completeness heuristic, independent of the stricter identity match.

    A complete associated transfer with a valid whole-book container and no partial
    indicators may proceed under the destination's explicit standing approval.
    This is recorded as transfer/container evidence, never a publisher certification.
    """
    if PARTIAL.search(release["title"]):
        return "The release is labelled as partial content"
    if parse_title_labels(release["title"]).part or names_one_part(release["title"]):
        return "The release is one part of a book released in parts; review it before importing"
    selected = [files[file.path] for file in group.files]
    if any(file["state"] != "inspected" for file in selected):
        return "Some media could not be inspected"
    if any(PARTIAL.search(file["path"]) for file in selected):
        return "A file is labelled as partial content"
    if group.medium == "ebook":
        if len(selected) != 1 or selected[0]["extension"] != "epub":
            return "This ebook grouping needs completeness review"
        return None
    if any(file["extension"] not in {"m4b", "mp3"} for file in selected):
        return "This audio format needs completeness review"
    if omitted_audio_paths is not None:
        reason = selected_audio_reason(group, omitted_audio_paths)
        if reason:
            return reason
    if len(selected) == 1:
        from app.domain.audio_manifest import single_part_name

        stem = PurePosixPath(selected[0]["path"]).stem
        title = getattr(group, "title", None) or release["title"]
        # A complete transfer of one explicitly labelled chapter/part is still
        # not a complete book. A real book named "Chapter 37" stays eligible.
        if single_part_name(stem, title):
            return "This audio filename identifies one part of a larger recording"
        tags = (selected[0].get("technical") or {}).get("tags", {})
        if str(tags.get("track", "1")) not in {"1", "1/1"} or str(tags.get("disc", "1")) not in {
            "1",
            "1/1",
        }:
            return "This audio file may be one part of a larger recording"
        return None
    # A verified complete transfer can establish the track set even if the
    # uploader omitted ID3 totals. Only one flat, gapless numbered sequence is
    # accepted; conflicting tags and multi-disc folders still require review.
    from app.importing.audio_order import numbered_sequence

    numbered = numbered_sequence(
        (file["path"] for file in selected), title=getattr(group, "title", None)
    )
    totals, tracks, discs = set(), [], set()
    for index, file in enumerate(selected):
        tags = (file.get("technical") or {}).get("tags", {})
        value = str(tags.get("track", ""))
        track = re.fullmatch(r"([1-9]\d{0,3})/([1-9]\d{0,3})", value)
        if not track:
            if not numbered or (value and (not value.isdigit() or int(value) != numbered[index])):
                return "Audio files need a complete numbered sequence or matching track totals"
            tracks.append(numbered[index])
            totals.add(len(selected))
        else:
            if numbered and int(track[1]) != numbered[index]:
                return "Audio track tags disagree with the file sequence"
            tracks.append(int(track[1]))
            totals.add(int(track[2]))
        discs.add(str(tags.get("disc", "1")))
    if (
        not discs <= {"1", "1/1"}
        or totals != {len(selected)}
        or sorted(tracks) != list(range(1, len(selected) + 1))
    ):
        return "Audio tracks are incomplete, duplicated or span unreviewed discs"
    return None


def importer_message(document):
    """Status after a finished download is handed to the library importer."""
    merging = any(item.get("conversion") for item in document.get("plan", {}).get("items", []))
    if merging:
        return "Creating one M4B from the MP3s, then adding it to the library"
    return "Matched books sent to the importer; awaiting library confirmation"


async def remember_run_error(identifier, error):
    """Keep the job's last unexpected error on its operation before retries end."""
    async with session_factory()() as db:
        row = await db.get(AutomaticImport, identifier)
        operation_id = row.operation_id if row else None
    if operation_id:
        await hold_reasons.remember_error(operation_id, error)


def _quoted(values):
    return ", ".join(f'"{value}"' for value in values if value)


def _group_hold(reason, group, match, files, requested):
    """The hold record for one file group, with its files and what they say."""
    record = hold_reasons.explain(reason)
    paths = [item.path for item in group.files if item.role == "media"] or [
        item.path for item in group.files
    ]
    titles, authors = [], []
    for path in paths:
        metadata = (files.get(path) or {}).get("metadata") or {}
        if metadata.get("title") and metadata["title"] not in titles:
            titles.append(metadata["title"])
        for name in metadata.get("authors") or []:
            if name not in authors:
                authors.append(name)
    facts = getattr(match, "evidence", None)
    identifiers = [
        f"{item.namespace.upper()} {item.value}" for item in getattr(facts, "identifiers", [])
    ]
    said = [f"files: {hold_reasons.file_list(paths)}"]
    said.append(f"file title: {_quoted(titles) or 'none'}")
    said.append(f"file authors: {_quoted(authors) or 'none'}")
    if identifiers:
        said.append("file identifiers: " + ", ".join(identifiers))
    if requested:
        said.append(f"requested: {requested}")
    return hold_reasons.with_detail(
        record,
        "; ".join(said),
        group_key=group.key,
        files=paths,
        file_titles=titles,
        file_authors=authors,
        file_identifiers=identifiers,
        requested=requested,
    )


async def _requested(db, members):
    """'"Title" by Author' for the requested book(s) of this download."""
    shown = []
    for member in members:
        work = await canonical_work(db, UUID(member.frozen["origin_work_id"]))
        text = f'"{work.title}"' + (f" by {', '.join(work.authors)}" if work.authors else "")
        if text not in shown:
            shown.append(text)
    return "; ".join(shown)


async def _with_catalog_lookup(db, row, record):
    """A failed catalog lookup adds the catalog's own error to the hold."""
    identifier = (row.evidence or {}).get("catalog_resolution")
    if not identifier:
        return record
    operation = await db.get(Operation, UUID(identifier))
    if not operation or operation.status not in {"failed", "needs-review", "cancelled"}:
        return record
    error = (operation.payload or {}).get("error")
    text = operation.message + (f" ({error})" if error else "")
    lookup = hold_reasons.explain(operation.message)
    return hold_reasons.with_detail(
        {**record, "fix": record["fix"] + "; " + lookup["fix"].lower()}
        if lookup["code"] == "catalog-lookup-failed"
        else record,
        f"catalog lookup: {text}",
        catalog_lookup={"status": operation.status, "message": operation.message, "error": error},
    )


async def _approval_change(db, row):
    """What changed since this automatic import was approved (not who changed it)."""
    policy = await db.get(AutomaticImportPolicy, row.policy_id)
    approver = await db.get(User, policy.approved_by) if policy else None
    changed = []
    if get_settings().recovery_mode:
        changed.append("recovery mode is on")
    if policy and not policy.enabled:
        changed.append("automatic import was turned off for this library")
    if policy and policy.generation != row.policy_generation:
        changed.append("the automatic import settings were changed and approved again")
    if not approver or not approver.active or approver.role != "admin":
        changed.append("the approving administrator is no longer an active administrator")
    if policy and not changed:
        destination = await db.get(ImportDestination, policy.destination_id)
        current = await destination_view(db, destination) if destination else None
        if not current or not current.publication_available:
            changed.append("the library destination is not available")
        elif current.revision != policy.configuration["destination_revision"]:
            changed.append("the library destination settings changed")
        else:
            changed.append("the download route no longer matches the approved one")
    return "what changed: " + "; ".join(changed)


def _last_error(operation):
    text = (operation.payload or {}).get("last_error") if operation else None
    return text or "BiblioHound did not keep the error text for this attempt"


def same_book_copies(choices, group_files, files):
    """Several passing groups that are one book: keep one, skip the other copies.

    T15-6 (2026-12-16; live: Dark Age, "Dark Age.epub" and "Dark Age.1.epub"). When
    every group chosen for a book is the same catalog edition, or the groups' media files
    are byte-identical, they are copies of one book: the first by file name (shortest, then
    alphabetical: the plain name before a ".1" duplicate) is imported and the others are
    skipped with the reason. Different editions of the book still hold for review.
    """
    by_work = {}
    for item in choices:
        by_work.setdefault(item.work_id, []).append(item)
    kept, skipped = [], []
    for items in by_work.values():
        if len(items) < 2:
            kept.extend(items)
            continue

        def content(item):
            return frozenset(
                (files.get(path) or {}).get("sha256") or f"unhashed:{path}"
                for path in group_files.get(item.group_key, [])
            )

        same_edition = len({item.version_id for item in items}) == 1
        identical = len({content(item) for item in items}) == 1
        if not same_edition and not identical:
            kept.extend(items)  # several editions: the caller holds them for review
            continue
        ordered = sorted(
            items,
            key=lambda item: min(
                ((len(path), path) for path in group_files.get(item.group_key, [])),
                default=(0, item.group_key),
            ),
        )
        kept.append(ordered[0])
        first = ", ".join(group_files.get(ordered[0].group_key, [])) or ordered[0].group_key
        why = "an identical file" if identical else "the same edition"
        for item in ordered[1:]:
            skipped.append(
                {
                    "group_key": item.group_key,
                    "reason": f"Another copy of this book ({why}) is imported instead: {first}",
                }
            )
    return kept, skipped


async def plan_ready(db, row, selection, inspection, approver, destination, current):
    await transaction_lock(db, f"inspection-plan:{inspection.id}")
    await download_reviews.validate_inspection(db, inspection.id)
    manifest_matches(selection, inspection)
    from app.importing import missing_files

    if (
        not isinstance(row, AutomaticImportContinuation)
        and missing_files.source_state(inspection.snapshot) == missing_files.MISSING
    ):
        # The downloaded files are gone (removed outside BiblioHound). Whatever this build would
        # decide about them, nothing can be imported: hold, and let the files-gone job close
        # the download and release its requests for the re-search, no blocklist (item 3,
        # widened to every hold by T15-5, 2026-12-16).
        row.evidence = {**row.evidence, "files_gone": True}
        hold_reasons.apply(row, hold_reasons.explain(missing_files.HOLD_REASON))
        await enqueue(db, "acquisition.files-gone", attempt_id=str(row.attempt_id))
        return
    grouping_revision, grouping = await current_grouping(db, inspection)
    if len(grouping.groups) > 100:
        raise HTTPException(409, "This collection exceeds the automatic review limit")
    members = await download_memberships.for_attempt(db, row.attempt_id)
    continuation = isinstance(row, AutomaticImportContinuation)
    if continuation:
        members = [
            item for item in members if str(item.id) in row.evidence["authorized_selection_ids"]
        ]
    works, wanted, work_members = set(), {}, {}
    for item in members:
        work_id = (await canonical_work(db, UUID(item.frozen["origin_work_id"]))).id
        works.add(work_id)
        work_members.setdefault(work_id, []).append(item)
        try:
            owner, intent, _ = await download_reviews.requester_authority(db, item)
        except HTTPException:
            continue
        outcomes = await assess(
            db, owner, intent.work_id, RequestSpec.model_validate(intent.specification)
        )
        if any(
            outcome["slot"] == item.frozen["slot"] and outcome["state"] == "wanted"
            for outcome in outcomes
        ):
            wanted.setdefault(work_id, []).append(item)
    files = {file["path"]: file for file in inspection.snapshot["files"]}
    requested = await _requested(db, members)
    omitted_audio_paths = None
    if selection.frozen.get("selected_paths"):
        descriptor = selection.frozen["descriptor"]
        file_scope = inspection.snapshot.get("source_kind") == "file"
        omitted_audio_paths = {
            str(
                PurePosixPath(item["path"])
                if file_scope
                else PurePosixPath(item["path"]).relative_to(descriptor["name"])
            )
            for item in descriptor["files"]
            if item["path"] not in selection.frozen["selected_paths"]
            and PurePosixPath(item["path"]).suffix.lower()
            in {".mp3", ".m4b", ".flac", ".aac", ".ogg", ".opus"}
        }
    choices, held, unresolved, skipped = [], [], [], []
    release_rejection = False
    covered_by_existing = set()
    for group in grouping.groups:
        match = await match_group(
            db, inspection.snapshot, grouping_revision, group, inspection=inspection
        )
        reason = content_reason(
            group, files, selection.frozen["release"], omitted_audio_paths=omitted_audio_paths
        )
        from app.importing.collection_recordings import conflict as recording_conflict

        reason = reason or recording_conflict(members, group, match.evidence)
        if reason and ("partial content" in reason or "incomplete" in reason):
            release_rejection = True
        if not reason:
            unresolved.append(match)
        candidate = next(
            (item for item in match.candidates if item.version_id == match.selected_version_id),
            None,
        )
        linked = None
        if (
            not reason
            and match.status != "matched"
            and len(grouping.groups) == 1
            and len(members) == 1
            and not continuation
            and not match.truncated
        ):
            from app.importing.linked_download import linked_version
            from app.importing.matching import candidate_evidence

            linked = await linked_version(
                db, approver, selection, inspection, group, grouping_revision, match=match
            )
            if linked:
                work = await canonical_work(db, linked.work_id)
                candidate = candidate_evidence(match.evidence, linked, work, work, False)
        if not reason and match.status != "matched" and not linked and not match.truncated:
            from app.importing.linked_download import linked_collection_version
            from app.importing.matching import candidate_evidence

            linked = await linked_collection_version(
                db, approver, members, inspection, group, grouping_revision, match
            )
            if linked:
                work = await canonical_work(db, linked.work_id)
                candidate = candidate_evidence(match.evidence, linked, work, work, False)
        if candidate and not reason:
            reason = recording_conflict(
                members,
                group,
                match.evidence,
                allowed_members=work_members.get(candidate.work_id, []),
            )
        if (match.status != "matched" and not linked) or not candidate:
            reason = reason or match.message
        elif candidate.work_id not in works:
            release_rejection = True
            reason = "Additional collection titles need an authorized acquisition scope"
        elif candidate.work_id not in wanted:
            skipped.append(
                {
                    "group_key": group.key,
                    "reason": "No authorized missing target remains for this book",
                }
            )
            continue
        else:
            try:
                version = await db.get(Version, candidate.version_id)
                last_error = None
                for member in wanted[candidate.work_id]:
                    try:
                        download_reviews.validate_version(
                            member.frozen["requirements"], version, inspection, group
                        )
                        break
                    except HTTPException as error:
                        last_error = error
                else:
                    raise last_error
                await download_reviews.validate_inspection(
                    db,
                    inspection.id,
                    version=version,
                    group=group,
                )
            except HTTPException as error:
                release_rejection = error.status_code == 422 or release_rejection
                reason = str(error.detail)
        if reason:
            held.append(
                {
                    "group_key": group.key,
                    "reason": reason,
                    "hold": _group_hold(reason, group, match, files, requested),
                }
            )
            continue
        if continuation and await db.scalar(
            select(ImportEntry.id)
            .where(
                ImportEntry.group_id == uuid5(inspection.id, group.key),
                ImportEntry.reserved.is_(True),
                ImportEntry.version_id == candidate.version_id,
                ImportEntry.destination_id == destination.id,
            )
            .limit(1)
        ):
            covered_by_existing.add(candidate.work_id)
            skipped.append(
                {
                    "group_key": group.key,
                    "reason": "An existing import already reserves these files",
                }
            )
            continue
        if linked:
            row.evidence = {
                **row.evidence,
                "linked_download": {
                    "selection_id": str(selection.id),
                    "work_id": str(candidate.work_id),
                    "version_id": str(candidate.version_id),
                    "group_key": group.key,
                    "basis": "saved-book-and-release-with-no-conflicting-file-metadata",
                },
            }
        choices.append(
            GroupSelection(
                group_key=group.key,
                work_id=candidate.work_id,
                version_id=candidate.version_id,
                full_content=True,
                match_revision=None if linked else match.revision,
            )
        )
    group_files = {
        group.key: [item.path for item in group.files if item.role == "media"]
        for group in grouping.groups
    }
    choices, copies = same_book_copies(choices, group_files, files)
    skipped.extend(copies)
    counts = Counter(item.work_id for item in choices)
    ambiguous = {work_id for work_id, count in counts.items() if count > 1}
    competing = [item for item in choices if item.work_id in ambiguous]
    for item in competing:
        others = [other.group_key for other in competing if other.work_id == item.work_id]
        record = hold_reasons.with_detail(
            hold_reasons.explain("Several file groups could satisfy this book"),
            "groups: "
            + "; ".join(hold_reasons.file_list(group_files.get(key, [key])) for key in others),
            groups={key: group_files.get(key, []) for key in others},
        )
        held.append(
            {
                "group_key": item.group_key,
                "reason": "Several file groups could satisfy this book; "
                "review their versions and grouping",
                "hold": record,
            }
        )
    choices = [item for item in choices if item.work_id not in ambiguous]
    if not choices and not continuation and len(members) == 1 and not ambiguous:
        from app.importing.catalog_resolution import schedule

        if await schedule(db, row, unresolved):
            return
    row.evidence = {
        **row.evidence,
        "schema_version": 1,
        "completeness_basis": "complete-transfer-and-supported-container",
        "held_groups": held,
        "skipped_groups": skipped,
        "excluded_files": [item.model_dump() for item in grouping.excluded],
    }
    if not choices and continuation and set(wanted) <= covered_by_existing:
        row.state, row.message = (
            "complete",
            "Joined books are available or covered by existing imports; no files republished",
        )
        return
    if not choices:
        if release_rejection:
            row.evidence = {**row.evidence, "release_rejection": True}
            await enqueue(
                db,
                "acquisition.reject-download",
                attempt_id=str(row.attempt_id),
            )
        file_problem = next(
            (
                file.get("reason")
                for file in files.values()
                if file["state"] != "inspected"
                and not is_extra(file["path"])
                and file.get("reason")
            ),
            None,
        )
        if held:
            record = held[0]["hold"]
            if len(held) > 1:
                record = {
                    **record,
                    "details": {
                        **record["details"],
                        "other_held_groups": [item["group_key"] for item in held[1:]],
                    },
                }
        else:
            listed = {
                path: file.get("reason") or file["state"]
                for path, file in files.items()
                if not is_extra(path)
            }
            record = hold_reasons.with_detail(
                hold_reasons.explain(file_problem or "No matching book files"),
                "files: "
                + (
                    hold_reasons.file_list(f"{path} ({state})" for path, state in listed.items())
                    or "none"
                ),
                files=listed,
            )
        record = await _with_catalog_lookup(db, row, record)
        hold_reasons.apply(row, record)
        await hold_reasons.notify_held(db, row)
        return
    profile = await current_profile(db)
    plan = await freeze_plan(
        db,
        approver,
        inspection.id,
        FreezeInput(
            inspection_revision=inspection.snapshot["revision"],
            profile_revision=fingerprint(profile.model_dump()),
            grouping_revision=grouping_revision,
            selections=choices,
            destinations={destination.medium: destination.id},
        ),
    )
    imported = await start_import(
        db,
        approver,
        plan.id,
        ImportInput(
            plan_revision=plan.revision,
            destinations={
                destination.medium: DestinationChoice(id=destination.id, revision=current.revision)
            },
        ),
        f"automatic-import:{row.id}",
    )
    row.import_run_id, row.state = imported.id, "importing"
    await enqueue(db, "acquisition.fulfillment", work_id=selection.frozen["origin_work_id"])
    row.message = importer_message(plan.document)
    if held or any(not is_extra(item.path) for item in grouping.excluded):
        row.message += "; other book files need review"


async def run(identifier):
    async with session_factory()() as db, db.begin():
        await transaction_lock(db, f"automatic-import:{identifier}")
        row = await db.get(AutomaticImport, identifier)
        if not row or row.state in {"held", "importing"}:
            return
        operation = await db.get(Operation, row.operation_id)
        try:
            async with db.begin_nested():
                policy, approver, destination, current = await check_policy(db, row)
                attempt = await db.get(DownloadAttempt, row.attempt_id)
                selection = await download_reviews.requesting_selection(
                    db, attempt, await db.get(AcquisitionSelection, attempt.selection_id)
                )
                await download_reviews.requester_authority(db, selection)
                if not approved(policy.configuration, current.probe, selection.frozen["mapping"]):
                    raise HTTPException(
                        409, "The completed source is outside this automatic import route"
                    )
                if not row.inspection_id:
                    proposal = await download_reviews.queue_view(db, approver, attempt, selection)
                    key = f"automatic-review:{row.id}"
                    if followed := (row.evidence or {}).get("followed_review"):
                        # Taking a reassigned review back is a new claim (item 5).
                        key += f":{followed['from_inspection']}"
                    claimed = await download_reviews.claim(
                        db, approver, attempt.id, proposal["revision"], key
                    )
                    row.inspection_id = claimed["inspection_id"]
                    row.state, row.message = (
                        "inspecting",
                        "Inspecting completed files for automatic import",
                    )
                else:
                    inspection = await db.get(DownloadInspection, row.inspection_id)
                    if inspection.state == "failed":
                        raise HTTPException(
                            409, "File inspection failed; open file review to correct it"
                        )
                    if inspection.state == "ready":
                        await plan_ready(
                            db, row, selection, inspection, approver, destination, current
                        )
        except (HTTPException, ValueError) as error:
            await db.refresh(row)
            row.state = "held"
            if isinstance(error, HTTPException) and error.status_code == 422 and row.inspection_id:
                row.evidence = {**(row.evidence or {}), "release_rejection": True}
                await enqueue(
                    db,
                    "acquisition.reject-download",
                    attempt_id=str(row.attempt_id),
                )
            if isinstance(error, HTTPException):
                record = hold_reasons.explain(str(error.detail))
                if record["code"] == "approval-changed":
                    record = hold_reasons.with_detail(
                        record, await _approval_change(db, row), status=error.status_code
                    )
            else:
                record = hold_reasons.with_detail(
                    hold_reasons.explain("File evidence changed"),
                    hold_reasons.error_summary(error),
                    error=hold_reasons.error_summary(error),
                )
            hold_reasons.apply(row, record)
            await hold_reasons.notify_held(db, row)
        operation.status = (
            "failed"
            if row.state == "held"
            else "completed"
            if row.state == "importing"
            else "running"
        )
        operation.message = row.message
        attempt = await db.get(DownloadAttempt, row.attempt_id)
        attempt.message = row.message
        (await db.get(Operation, attempt.operation_id)).message = row.message
