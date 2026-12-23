import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr
from sqlalchemy import String, and_, case, cast, exists, func, or_, select, text, union
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased

from app.api.dependencies import Admin, CurrentUser, Database, Member
from app.api.operations import OperationView
from app.api.quick_add_feedback import QuickAddView, quick_add_view
from app.db.models import (
    AcquisitionIntent,
    AcquisitionReason,
    AcquisitionSelection,
    AcquisitionTarget,
    AssetContains,
    AuditEvent,
    AutomaticImport,
    AutomaticImportContinuation,
    BookList,
    DownloadAttempt,
    DownloadHandoff,
    DownloadMembership,
    DownloadRecovery,
    DownloadRepair,
    FrozenImportPlan,
    ImportEntry,
    ImportRun,
    Integration,
    Library,
    LibraryAsset,
    LibraryGrant,
    Operation,
    User,
    Version,
    Work,
)
from app.domain.acquisition import (
    RequestOptions,
    RequestReason,
    RequestSpec,
    assess,
    evaluate,
    submit,
    validate_request,
)
from app.domain.availability import owned_coverage
from app.domain.display_requests import ExistingCopyHint, existing_copy_hints
from app.domain.download_attempts import ADMIN_RECHECKS, admin_may_recheck
from app.domain.list_series import SeriesPlanView
from app.domain.permissions import (
    AUTO_APPROVE,
    AUTO_APPROVE_AUDIO,
    AUTO_APPROVE_EBOOK,
    MANAGE_REQUESTS,
    auto_approves,
    effective_permissions,
    has,
)
from app.domain.release_profiles import ProfileSnapshot
from app.domain.request_preferences import PreferenceChoice, resolve
from app.domain.work_graph import acquisition_lock, canonical_map, canonical_work, family_ids
from app.importing import hold_reasons
from app.status_names import PENDING_MESSAGE, PENDING_MESSAGES, status_name

router = APIRouter(prefix="/requests", tags=["requests"])
logger = logging.getLogger(__name__)
# One filter page projects at most this many candidates. The rest resume from next_offset.
_FILTER_SCAN_LIMIT = 40


OPEN_REQUESTS = "requests.open"
SEARCH_DATES = "t19_search_dates"
NONE_QUALIFIED = "No release qualified for automatic download"


async def last_search(db, intent_id):
    """When a request was last searched; a request page reads every card's at once
    (_request_relations), so one card costs no query."""
    from app.domain.wanted_research import last_searched

    cache = db.info.get(SEARCH_DATES)
    if cache is not None and intent_id in cache[0]:
        return cache[1].get(intent_id)
    return (await last_searched(db, [intent_id])).get(intent_id)


async def search_dates(db, intent_id):
    """T19-2, T22: when a waiting request was last searched and is next searched."""
    from app.domain.waiting_release import timing

    return timing(await last_search(db, intent_id))


class RequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_id: UUID
    specification: RequestOptions
    reason: RequestReason = Field(default_factory=RequestReason)
    release_preferences: PreferenceChoice | None = None
    expected_preference_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class HoldView(BaseModel):
    """Where an import stopped, why, and what fixes it (0.9.3 structured hold reason)."""

    stage: Literal["search", "download", "processing", "import", "library"]
    code: str
    reason: str
    fix: str


def file_review_for(target, user):
    """T23 (C1): a hold whose fix is "In file review, …". Administrators get a link
    straight to it; members, who cannot open file review, are told an administrator does it."""
    fix = target.hold.fix if target.hold else ""
    if "file review" not in fix.lower():
        return
    if user.role == "admin":
        target.review_path = "/organization/inspections" + (
            f"?inspection={target.inspection_id}" if target.inspection_id else ""
        )
    else:
        target.hold = target.hold.model_copy(
            update={
                "fix": "nothing for you to do; an administrator reviews these files and "
                "imports the right edition"
            }
        )


def member_view(target, user):
    """T41: a member sees one plain sentence that says what
    happens next; the stage, reason and fix move to Details (administrators keep them)."""
    if user.role == "admin" or not target.hold or target.state == "satisfied":
        return
    from app.domain.plain_messages import member_next

    hold = target.hold
    sentence = member_next(hold.stage, hold.code)
    technical = f"Stopped at {hold.stage}: {hold.reason}."
    target.details = technical if not target.details else f"{technical} {target.details}"
    target.message = target.review_message = sentence
    target.hold = None


def _hold_view(record):
    if not isinstance(record, dict) or not record.get("stage"):
        return None
    return HoldView(**{key: record[key] for key in ("stage", "code", "reason", "fix")})


class TargetView(BaseModel):
    slot: str
    state: str
    message: str
    # T37 (the plain-message rule): ``message`` is one plain sentence; the technical detail
    # (counts, check names, release names for administrators) is folded here.
    details: str | None = None
    source_artifact_id: UUID | None = None
    next_action: Literal["none", "search", "selected-release", "downloads", "book"] = "none"
    progress: float | None = None
    download_speed: int | None = None
    eta_seconds: int | None = None
    client_state: str | None = None
    import_state: str | None = None
    selection_status: str | None = None
    # T23-2: an administrator may choose one of the releases the last search found.
    can_choose_release: bool = False
    # T23 (C1): administrators open the held import in file review from the request.
    review_path: str | None = None
    attempt_state: str | None = None
    attempt_id: UUID | None = None
    can_view_download_history: bool = False
    can_cancel: bool = False
    can_recheck: bool = False
    # T41: an administrator retries a held import here.
    can_retry_import: bool = False
    needs_review: bool = False
    shared_download: bool = False
    can_claim: bool = False
    review_revision: str | None = None
    inspection_id: UUID | None = None
    review_retry: bool = False
    review_reassignment: bool = False
    review_message: str | None = None
    attempt_message: str | None = None
    repair_message: str | None = None
    hold: HoldView | None = None
    can_repair: bool = False
    shared_books: list[str] = Field(default_factory=list)
    transfer_notes: list[str] = Field(default_factory=list)
    # T44.1: the status shown, a key of the shared list of names (see ``_chip``).
    status: str = "wanted"
    # Held with nothing automatic left to try: counted by the admin attention bar.
    _download_needs_admin: bool = PrivateAttr(default=False)


class ReasonView(BaseModel):
    label: str
    id: UUID
    kind: str
    active: bool
    list_id: UUID | None
    approval_status: str = "approved"
    decision_note: str | None = None
    release_policy: ProfileSnapshot | None = None


class RequestView(BaseModel):
    id: UUID
    work_id: UUID
    work_title: str
    owner_name: str = ""
    # T43: other approved requests waiting for the same book (administrators only).
    also_waiting: list[str] = []
    can_open_book: bool = False
    can_decide: bool = False
    can_start_download: bool = False
    can_withdraw: bool = False
    # T22: owner or administrator may start a search now (POST /requests/{id}/search).
    can_search_now: bool = False
    approval_status: str = "approved"
    cover_url: str | None = None
    authors: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    specification: RequestSpec
    targets: list[TargetView]
    reasons: list[ReasonView]
    description: str
    release_policy: ProfileSnapshot | None = None


class PreviewView(BaseModel):
    existing_copies: list[ExistingCopyHint] = Field(default_factory=list)
    specification: RequestSpec
    targets: list[TargetView]
    download_available: bool = False
    release_policy: ProfileSnapshot | None = None
    series_scope: SeriesPlanView | None = None


class SubmittedView(BaseModel):
    request: RequestView
    operation: OperationView


class RequestPage(BaseModel):
    items: list[RequestView]
    total: int
    offset: int
    limit: int
    next_offset: int | None = None
    total_bounded: bool = False


async def owned_intent(db, user, intent_id):
    intent = await db.scalar(
        select(AcquisitionIntent).where(
            AcquisitionIntent.id == intent_id,
            AcquisitionIntent.owner_id == user.id,
        )
    )
    if not intent:
        raise HTTPException(404, "Request not found")
    return intent


async def readable_intent(db, user, intent_id):
    intent = await db.get(AcquisitionIntent, intent_id)
    if intent and (intent.owner_id == user.id or has(user, MANAGE_REQUESTS)):
        return intent
    raise HTTPException(404, "Request not found")


def _download_modes(user) -> list[str] | None:
    """None covers every medium. An empty list cannot start an approval download."""
    if not has(user, MANAGE_REQUESTS):
        return []
    perms = effective_permissions(user)
    if user.role == "admin" or perms & AUTO_APPROVE:
        return None
    ebook = bool(perms & AUTO_APPROVE_EBOOK)
    audio = bool(perms & AUTO_APPROVE_AUDIO)
    if ebook and audio:
        return None
    if ebook:
        return ["ebook"]
    if audio:
        return ["audio"]
    return []


def _ready_for_download():
    mode = func.coalesce(AcquisitionIntent.specification["mode"].astext, "")
    perms = User.permissions
    umbrella = perms.bitwise_and(AUTO_APPROVE) != 0
    ebook = perms.bitwise_and(AUTO_APPROVE_EBOOK) != 0
    audio = perms.bitwise_and(AUTO_APPROVE_AUDIO) != 0
    specific = or_(
        and_(mode == "ebook", ebook),
        and_(mode == "audio", audio),
        and_(mode.not_in(["ebook", "audio"]), ebook, audio),
    )
    owner_can = and_(
        User.active.is_(True),
        or_(
            User.role == "admin",
            and_(User.role != "viewer", User.permissions.is_(None)),
            and_(User.role != "viewer", or_(umbrella, specific)),
        ),
    )
    return [
        exists(
            select(AcquisitionReason.id).where(
                AcquisitionReason.intent_id == AcquisitionIntent.id,
                AcquisitionReason.active.is_(True),
                AcquisitionReason.approval_status == "approved",
            )
        ),
        ~exists(
            select(AcquisitionReason.id).where(
                AcquisitionReason.intent_id == AcquisitionIntent.id,
                AcquisitionReason.active.is_(True),
                AcquisitionReason.approval_status == "pending",
            )
        ),
        ~exists(select(User.id).where(User.id == AcquisitionIntent.owner_id, owner_can)),
        ~exists(
            select(Operation.id).where(
                Operation.kind == "acquisition.quick-add",
                Operation.status.in_(["queued", "running", "completed"]),
                Operation.payload["approval_dispatch"].astext == "true",
                Operation.payload["command"]["work_id"].astext
                == cast(AcquisitionIntent.work_id, String),
            )
        ),
    ]


def approval_of(reasons) -> str:
    active = [reason for reason in reasons if reason.active]
    if any(reason.approval_status == "pending" for reason in active):
        return "pending"
    if any(reason.approval_status == "approved" for reason in active):
        return "approved"
    if any(reason.approval_status == "declined" for reason in active):
        return "declined"
    return "approved"


_LIVE_DOWNLOADS = ("queued", "preflight", "submitting", "uncertain", "downloading", "held")
RequestStatus = Literal[
    "pending",
    "downloading",
    "library",
    "declined",
    "withdrawn",
    "review",
    "waiting",
    "stuck",
    "attention",
]
# T44: the four lines under Needs attention. Every request that
# needs attention is in exactly one of them, so they always add up to its number.
ATTENTION_LINES = ("pending", "waiting", "stuck", "review")
# Lines and lists only an administrator has; the card decides which line it is in.
ADMIN_LISTS = {"review", "waiting", "stuck", "attention"}


def _active_reasons(*extra):
    return select(AcquisitionReason.id).where(
        AcquisitionReason.intent_id == AcquisitionIntent.id,
        AcquisitionReason.active.is_(True),
        *extra,
    )


def _import_entries(*states):
    return (
        select(ImportEntry.id)
        .join(ImportRun, ImportRun.id == ImportEntry.run_id)
        .join(FrozenImportPlan, FrozenImportPlan.id == ImportRun.plan_id)
        .where(
            FrozenImportPlan.inspection_id == DownloadAttempt.inspection_id,
            ImportEntry.state.in_(states),
        )
        .correlate(DownloadAttempt)
        .exists()
    )


def _review_clause():
    """Completed transfers still waiting for an administrator import review."""
    active_handoff = exists().where(
        DownloadHandoff.attempt_id == DownloadAttempt.id,
        DownloadHandoff.active.is_(True),
    )
    committed_member = (
        select(DownloadMembership.selection_id)
        .join(AcquisitionSelection, AcquisitionSelection.id == DownloadMembership.selection_id)
        .where(
            DownloadMembership.attempt_id == DownloadAttempt.id,
            AcquisitionSelection.state == "committed",
        )
        .correlate(DownloadAttempt)
        .exists()
    )
    return and_(
        DownloadAttempt.state == "complete",
        or_(
            committed_member,
            select(AcquisitionSelection.id)
            .where(
                AcquisitionSelection.id == DownloadAttempt.selection_id,
                AcquisitionSelection.state == "committed",
            )
            .correlate(DownloadAttempt)
            .exists(),
        ),
        or_(
            _import_entries("held", "cancel-held"),
            and_(
                ~exists().where(
                    AutomaticImport.attempt_id == DownloadAttempt.id,
                    AutomaticImport.state.in_(["queued", "inspecting", "importing", "complete"]),
                ),
                ~_import_entries("queued", "publishing", "awaiting-library", "cancelling"),
                or_(
                    DownloadAttempt.inspection_id.is_(None),
                    active_handoff,
                    exists().where(
                        AutomaticImport.attempt_id == DownloadAttempt.id,
                        AutomaticImport.state == "held",
                    ),
                ),
            ),
        ),
    )


def _attempt_exists(*extra, wanted_target: bool = False):
    """True when this request's selection is the transfer or one of its members.

    wanted_target keeps the match on that selection's own target. A finished ebook
    then stays out of Downloading while a different format is still wanted.
    """

    def linked(statement):
        conditions = [AcquisitionSelection.intent_id == AcquisitionIntent.id, *extra]
        if wanted_target:
            statement = statement.join(
                AcquisitionTarget, AcquisitionTarget.id == AcquisitionSelection.target_id
            )
            conditions.append(AcquisitionTarget.state == "wanted")
        return exists(statement.where(*conditions))

    member = linked(
        select(DownloadAttempt.id)
        .join(DownloadMembership, DownloadMembership.attempt_id == DownloadAttempt.id)
        .join(AcquisitionSelection, AcquisitionSelection.id == DownloadMembership.selection_id)
    )
    direct = linked(
        select(DownloadAttempt.id).join(
            AcquisitionSelection, AcquisitionSelection.id == DownloadAttempt.selection_id
        )
    )
    return or_(member, direct)


def _selection_review():
    """Latest held selection for an unfulfilled slot belongs in Requests → Review."""
    from app.domain.waiting_release import NO_RELEASES

    # A search that found nothing waits; it is not review.
    found_nothing = and_(
        Operation.status == "held",
        func.coalesce(Operation.payload["command"]["result_id"].astext, "") == "",
        func.jsonb_array_length(func.coalesce(Operation.payload["decisions"], cast("[]", JSONB)))
        == 0,
        Operation.message.startswith(NO_RELEASES),
    )
    # T22 (2026-12-18): releases found but none qualified also waits; the hourly
    # re-search tries again and the card says why. It is not counted under Review.
    none_qualified = and_(
        Operation.status == "held",
        func.coalesce(Operation.payload["command"]["result_id"].astext, "") == "",
        Operation.message.startswith(NONE_QUALIFIED),
    )
    latest = (
        select(case((or_(found_nothing, none_qualified), "waiting"), else_=Operation.status))
        .where(
            Operation.kind == "acquisition.auto-select",
            Operation.owner_id == AcquisitionIntent.owner_id,
            Operation.payload["command"]["intent_id"].astext == cast(AcquisitionIntent.id, String),
            Operation.payload["command"]["slot"].astext == AcquisitionTarget.slot,
        )
        .order_by(Operation.created_at.desc(), Operation.id.desc())
        .limit(1)
        .correlate(AcquisitionIntent, AcquisitionTarget)
        .scalar_subquery()
    )
    prepared = (
        select(AcquisitionSelection.id)
        .where(
            AcquisitionSelection.target_id == AcquisitionTarget.id,
            AcquisitionSelection.state.in_(["prepared", "committed"]),
        )
        .correlate(AcquisitionTarget)
        .exists()
    )
    return (
        select(AcquisitionTarget.id)
        .where(
            AcquisitionTarget.intent_id == AcquisitionIntent.id,
            AcquisitionTarget.state == "wanted",
            latest == "held",
            ~prepared,
        )
        .correlate(AcquisitionIntent)
        .exists()
    )


def _partial_collection_review():
    """A requested book omitted from a partial import still needs file review."""
    roots, imported = canonical_map(), canonical_map()
    root = (
        select(roots.c.work_id)
        .where(roots.c.origin_id == AcquisitionIntent.work_id)
        .correlate(AcquisitionIntent)
        .scalar_subquery()
    )
    planned = (
        select(ImportEntry.id)
        .join(Version, Version.id == ImportEntry.version_id)
        .join(imported, imported.c.origin_id == Version.work_id)
        .join(ImportRun, ImportRun.id == ImportEntry.run_id)
        .join(FrozenImportPlan, FrozenImportPlan.id == ImportRun.plan_id)
        .where(
            FrozenImportPlan.inspection_id == AutomaticImport.inspection_id,
            imported.c.work_id == root,
            Version.medium == AcquisitionSelection.frozen["requirements"]["medium"].astext,
            ImportEntry.state != "cancelled",
        )
        .correlate(AutomaticImport, AcquisitionIntent, AcquisitionSelection)
        .exists()
    )
    partial = (
        select(AutomaticImport.id)
        .where(
            AutomaticImport.attempt_id == DownloadAttempt.id,
            AutomaticImport.import_run_id.is_not(None),
            AutomaticImport.evidence["held_groups"] != [],
            ~planned,
        )
        .correlate(DownloadAttempt, AcquisitionIntent, AcquisitionSelection)
        .exists()
    )
    return _attempt_exists(DownloadAttempt.state == "complete", partial, wanted_target=True)


def _status_filters(status: RequestStatus):
    if status == "pending":
        return [exists(_active_reasons(AcquisitionReason.approval_status == "pending"))]
    if status == "declined":
        return [
            exists(_active_reasons(AcquisitionReason.approval_status == "declined")),
            ~exists(_active_reasons(AcquisitionReason.approval_status == "pending")),
            ~exists(_active_reasons(AcquisitionReason.approval_status == "approved")),
        ]
    if status == "withdrawn":
        return [~exists(_active_reasons())]
    if status == "library":
        return [_library_candidate()]
    if status == "downloading":
        return [
            or_(
                _attempt_exists(DownloadAttempt.state.in_(_LIVE_DOWNLOADS)),
                _attempt_exists(DownloadAttempt.state == "complete", wanted_target=True),
                _committed_selection(),
            )
        ]
    # The three lines share one candidate set, so no card can fall between them.
    candidates = _attention_candidates(waiting=True)
    if status == "attention":
        # A union, not one more OR: the two halves are planned, and stay fast, on their own.
        found = union(
            select(AcquisitionIntent.id).where(candidates),
            select(AcquisitionIntent.id).where(*_status_filters("pending")),
        ).subquery()
        return [AcquisitionIntent.id.in_(select(found.c.id))]
    return [candidates]


def _review_candidates():
    return or_(_attempt_exists(_review_clause()), _selection_review(), _partial_collection_review())


def _attention_candidates(*, waiting=False):
    """Requests that may need an administrator; the card decides (see _matches_card).

    A held download, or an "uncertain" one that nothing will check again, plus everything
    in Review. An "uncertain" download with a running or scheduled check is still being
    handled automatically, so it is left out. With ``waiting`` (T25-6, the Needs attention
    filter), also approved requests still wanted or paused: held imports, requests waiting
    with no qualifying release and paused ones; the admin bar's count leaves those out.
    """
    stuck = and_(
        DownloadAttempt.state == "uncertain",
        DownloadAttempt.next_check_at.is_(None),
        or_(DownloadAttempt.lease_until.is_(None), DownloadAttempt.lease_until <= func.now()),
    )
    return and_(
        exists(_active_reasons(AcquisitionReason.approval_status != "declined")),
        or_(
            _attempt_exists(DownloadAttempt.state == "held"),
            _attempt_exists(stuck),
            _review_candidates(),
            *(
                [
                    and_(
                        exists(_active_reasons(AcquisitionReason.approval_status == "approved")),
                        exists(
                            select(AcquisitionTarget.id).where(
                                AcquisitionTarget.intent_id == AcquisitionIntent.id,
                                AcquisitionTarget.state.in_(["wanted", "paused"]),
                            )
                        ),
                    )
                ]
                if waiting
                else []
            ),
        ),
    )


def _committed_selection():
    """A committed release is Downloading on the card before any transfer exists."""
    return exists(
        select(AcquisitionSelection.id).where(
            AcquisitionSelection.intent_id == AcquisitionIntent.id,
            AcquisitionSelection.state == "committed",
        )
    )


def _stored_satisfied():
    return exists(
        select(AcquisitionTarget.id).where(
            AcquisitionTarget.intent_id == AcquisitionIntent.id,
            AcquisitionTarget.state == "satisfied",
        )
    )


def _owner_visible_library():
    """A present copy the request owner can see. Rules are applied after this candidate set."""
    return exists(
        select(LibraryAsset.id)
        .join(Library, Library.id == LibraryAsset.library_id)
        .join(Integration, Integration.id == Library.integration_id)
        .join(AssetContains, AssetContains.asset_id == LibraryAsset.id)
        .join(User, User.id == AcquisitionIntent.owner_id)
        .where(
            AssetContains.work_id.in_(family_ids(AcquisitionIntent.work_id)),
            LibraryAsset.state == "present",
            owned_coverage(),
            Library.accessible.is_(True),
            Integration.enabled.is_(True),
            or_(
                User.role == "admin",
                exists(
                    select(LibraryGrant.library_id).where(
                        LibraryGrant.library_id == Library.id,
                        LibraryGrant.user_id == User.id,
                    )
                ),
            ),
        )
    )


def _library_candidate():
    return or_(_stored_satisfied(), _owner_visible_library())


def _title_sort():
    """Sort by the canonical title the card shows, then the original work title."""
    mapping = canonical_map()
    canonical = aliased(Work)
    origin = aliased(Work)
    canonical_title = (
        select(canonical.title)
        .join(mapping, mapping.c.work_id == canonical.id)
        .where(mapping.c.origin_id == AcquisitionIntent.work_id)
        .limit(1)
        .scalar_subquery()
    )
    origin_title = (
        select(origin.title).where(origin.id == AcquisitionIntent.work_id).scalar_subquery()
    )
    return func.coalesce(canonical_title, origin_title)


def _chip(card, target) -> str:
    """The one status of a target: a key of the shared list of names (status_names.json).

    The card shows it (``TargetView.status``) and the lists count by it (T44.1)."""
    if not any(reason.active for reason in card.reasons):
        return "withdrawn"
    if card.approval_status == "declined" or target.message == "Request declined":
        return "declined"
    if card.approval_status == "pending" or target.message in PENDING_MESSAGES:
        return "pending"
    # T43: a book verified in the library is in the library,
    # whatever an older attempt of it still records; it leaves Downloading.
    if target.state == "satisfied":
        return "library"
    if getattr(target, "_download_needs_admin", False):
        return "stuck"
    if getattr(target, "needs_review", False):
        return "review"
    if target.attempt_state in {"queued", "preflight"}:
        return "queued"
    if target.attempt_state in _LIVE_DOWNLOADS:
        return "downloading"
    if target.state == "awaiting-inventory":
        return "check-inventory"
    if target.state == "paused":
        return "stuck"
    if target.attempt_state == "complete":
        return "importing"
    if target.next_action == "downloads" and target.attempt_state != "cancelled":
        return "downloading"
    selection = getattr(target, "selection_status", None)
    if selection in _SELECTION_CHIPS:
        return _SELECTION_CHIPS[selection]
    if target.state == "cancelled":
        return "withdrawn"
    return "wanted"


_SELECTION_CHIPS = {
    "waiting": "waiting",
    "waiting-release": "waiting",
    "held": "review",
    "failed": "not-started",
    "searching": "searching",
    "scheduled": "request-queued",
    "queued": "preparing",
    "running": "preparing",
}
# The steps of a download that is under way, all listed under Downloading.
_DOWNLOADING = {
    "downloading", "queued", "importing", "preparing", "searching", "request-queued",
}  # fmt: skip


def _matches_card(card, status: str) -> bool:
    chips = [_chip(card, target) for target in card.targets]
    if status == "library":
        return "library" in chips
    if status == "downloading":
        # A held transfer stays listed here too: members have no Stuck tab.
        return any(
            chip in _DOWNLOADING or (chip == "stuck" and target.attempt_state in _LIVE_DOWNLOADS)
            for chip, target in zip(chips, card.targets, strict=True)
        )
    if status == "attention":
        return _attention_line(card) is not None
    if status in ADMIN_LISTS:
        return _attention_line(card) == status
    return True


def _attention_line(card) -> str | None:
    """The one of the four lines a request is in, or None when it needs nobody.

    Of a request's formats the most pressing one decides, by the chip the card shows."""
    if card.approval_status == "pending":
        return "pending"
    chips = {_chip(card, target) for target in card.targets}
    held = any(
        getattr(target, "_download_needs_admin", False) and _chip(card, target) == "stuck"
        for target in card.targets
    )
    if held:
        return "stuck"
    return next((line for line in ("review", "waiting", "stuck") if line in chips), None)


def _attention_kind(card) -> str | None:
    """The line of a request, with a paused one told apart from a held download."""
    line = _attention_line(card)
    if line != "stuck":
        return line
    held = any(getattr(target, "_download_needs_admin", False) for target in card.targets)
    return "held" if held else "paused"


async def _admin_recheck_notes(db, attempt) -> list[str]:
    """Who rechecked this download on the owner's behalf, newest first."""
    notes = []
    for entry in reversed((attempt.receipt or {}).get(ADMIN_RECHECKS, [])):
        admin = await db.get(User, UUID(entry["by"]))
        who = f"{admin.display_name} (admin)" if admin else "a former admin"
        at = datetime.fromisoformat(entry["at"]).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        notes.append(f"Rechecked by {who} · {at}")
    return notes


async def _decorate_target(db, user, intent, target: TargetView, *, row) -> None:
    if not row:
        return
    selection_id = await db.scalar(
        select(AcquisitionSelection.id)
        .where(
            AcquisitionSelection.target_id == row.id,
            or_(
                AcquisitionSelection.state.in_(["prepared", "committed", "fulfilled"]),
                exists().where(DownloadRecovery.selection_id == AcquisitionSelection.id),
            ),
        )
        .order_by(AcquisitionSelection.created_at.desc())
        .limit(1)
    )
    if not selection_id:
        return
    attempt = await db.scalar(
        select(DownloadAttempt)
        .join(DownloadMembership, DownloadMembership.attempt_id == DownloadAttempt.id)
        .where(DownloadMembership.selection_id == selection_id)
        .order_by(DownloadAttempt.created_at.desc())
        .limit(1)
    )
    if not attempt:
        attempt = await db.scalar(
            select(DownloadAttempt)
            .where(DownloadAttempt.selection_id == selection_id)
            .order_by(DownloadAttempt.created_at.desc())
            .limit(1)
        )
    if not attempt:
        return
    raw = (attempt.observation or {}).get("progress")
    now = datetime.now(UTC)
    repair = await db.scalar(
        select(DownloadRepair)
        .where(DownloadRepair.attempt_id == attempt.id, DownloadRepair.state == "pending")
        .limit(1)
    )
    members = list(
        await db.scalars(
            select(AcquisitionSelection)
            .join(DownloadMembership, DownloadMembership.selection_id == AcquisitionSelection.id)
            .where(DownloadMembership.attempt_id == attempt.id)
            .order_by(AcquisitionSelection.id)
        )
    )
    target.attempt_id = attempt.id
    target.attempt_state = attempt.state
    target.progress = (
        float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None
    )
    from app.adapters.qbittorrent import optional_metric

    observation = attempt.observation or {}
    target.download_speed = optional_metric(observation.get("download_speed"))
    target.eta_seconds = optional_metric(observation.get("eta_seconds"), maximum=8640000)
    target.client_state = observation.get("state")
    automatic = await db.scalar(
        select(AutomaticImport).where(AutomaticImport.attempt_id == attempt.id)
    )
    if automatic:
        target.import_state = automatic.state
        if target.state != "satisfied":
            target.message = automatic.message
            if automatic.state == "held":
                target.needs_review = True
                target.review_message = automatic.message
                target.hold = _hold_view(
                    automatic.evidence.get("hold") or hold_reasons.explain(automatic.message)
                )
            elif automatic.import_run_id and automatic.evidence.get("held_groups"):
                selected = await db.get(AcquisitionSelection, selection_id)
                planned = await db.scalar(
                    select(ImportEntry.id)
                    .join(Version, Version.id == ImportEntry.version_id)
                    .join(ImportRun, ImportRun.id == ImportEntry.run_id)
                    .join(FrozenImportPlan, FrozenImportPlan.id == ImportRun.plan_id)
                    .where(
                        FrozenImportPlan.inspection_id == automatic.inspection_id,
                        Version.work_id.in_(family_ids(intent.work_id)),
                        Version.medium == selected.frozen["requirements"]["medium"],
                        ImportEntry.state != "cancelled",
                    )
                    .limit(1)
                )
                if not planned:
                    target.import_state = "held"
                    target.needs_review = True
                    target.message = target.review_message = (
                        "This book's files need review; other books in the collection were imported"
                    )
                    held_groups = automatic.evidence["held_groups"]
                    target.hold = _hold_view(
                        hold_reasons.with_detail(
                            hold_reasons.explain(
                                "This book's files were held while other books in the "
                                "collection were imported",
                                code="collection-mapping",
                            ),
                            "held: "
                            + "; ".join(
                                (item.get("hold") or {}).get("reason") or item["reason"]
                                for item in held_groups
                            ),
                        )
                    )
                    if user.role == "admin":
                        target.inspection_id = automatic.inspection_id
    target.shared_download = len(members) > 1
    target.shared_books = [
        label for item in members if item.id != selection_id and (label := _shared_book(item))
    ]
    if attempt.state in {"held", "uncertain"} and attempt.message:
        target.attempt_message = attempt.message
    if repair:
        target.repair_message = repair.message
    target.transfer_notes = [
        (
            f"Additional books ({status_name('review')}): " + item.message
            if item.state == "held"
            else "Additional books: " + item.message
        )
        for item in await db.scalars(
            select(AutomaticImportContinuation)
            .where(
                AutomaticImportContinuation.attempt_id == attempt.id,
                AutomaticImportContinuation.state != "complete",
            )
            .order_by(AutomaticImportContinuation.created_at, AutomaticImportContinuation.id)
        )
    ]
    target.transfer_notes += await _admin_recheck_notes(db, attempt)
    owns = attempt.owner_id == user.id
    # Administrators may view and Recheck another user's held download (#80, D7c).
    target.can_view_download_history = owns or user.role == "admin"
    if target.state == "satisfied":
        return
    recovering = await db.scalar(
        select(DownloadRecovery.id).where(DownloadRecovery.attempt_id == attempt.id).limit(1)
    )
    target.can_cancel = owns and not attempt.external_may_exist and attempt.state != "cancelled"
    target.can_recheck = (
        (owns or admin_may_recheck(user, attempt))
        and not recovering
        and attempt.state != "cancelled"
        and not repair
        and (not attempt.lease_until or attempt.lease_until <= now)
        and (not attempt.next_check_at or attempt.next_check_at <= now)
    )
    target.can_repair = not recovering and await _can_repair(db, user, attempt, repair, now)
    # A replacement search or a repair is still handling it; otherwise an admin must act.
    target._download_needs_admin = (
        not recovering
        and not repair
        and (
            attempt.state == "held"
            or attempt.state == "uncertain"
            and not attempt.next_check_at
            and (not attempt.lease_until or attempt.lease_until <= now)
        )
    )
    if attempt.state != "complete":
        return
    queued = await db.scalar(
        select(DownloadAttempt.id).where(DownloadAttempt.id == attempt.id, _review_clause())
    )
    if not queued and not target.needs_review:
        return
    target.needs_review = True
    if automatic and automatic.import_run_id:
        blocked = await db.scalar(
            select(ImportEntry)
            .where(
                ImportEntry.run_id == automatic.import_run_id,
                ImportEntry.state.in_(["held", "cancel-held"]),
            )
            .limit(1)
        )
        if blocked:
            from app.importing.entry_holds import entry_record

            target.import_state = "held"
            if automatic.state == "held" and automatic.evidence.get("hold"):
                # The automatic import already records this step's structured reason.
                target.review_message = automatic.message
            else:
                record = entry_record(blocked)
                target.review_message = hold_reasons.message(record)
                target.hold = _hold_view(record)
    if user.role == "admin" and attempt.state == "complete" and automatic is not None:
        target.can_retry_import = automatic.state == "held" or bool(
            automatic.import_run_id
            and await db.scalar(
                select(ImportEntry.id)
                .where(
                    ImportEntry.run_id == automatic.import_run_id,
                    ImportEntry.state == "held",
                )
                .limit(1)
            )
        )
    if user.role != "admin":
        target.review_message = (
            target.review_message or "An administrator needs to review this download"
        )
        return
    from app.domain.download_reviews import queue_view

    selection = await db.get(AcquisitionSelection, attempt.selection_id)
    if not selection:
        return
    try:
        review = await queue_view(db, user, attempt, selection)
    except (HTTPException, AttributeError, KeyError, TypeError, ValueError):
        logger.exception("Skipped review details for attempt %s", attempt.id)
        target.needs_review = True
        target.review_message = "The review details could not be read"
        return
    target.needs_review = True
    target.can_claim = bool(review["can_claim"])
    target.review_message = target.review_message or review["message"]
    target.review_revision = review["revision"]
    target.inspection_id = review["inspection_id"]
    target.review_retry = bool(review["retry"])
    target.review_reassignment = bool(review["reassignment"])


def _shared_book(selection) -> str | None:
    frozen = selection.frozen or {}
    title = frozen.get("work_title")
    if not isinstance(title, str) or not title:
        return None
    medium = (frozen.get("requirements") or {}).get("medium")
    return title + " · " + ("Audiobook" if medium == "audio" else "Ebook")


async def _can_repair(db, user, attempt, repair, now) -> bool:
    if (
        user.role != "admin"
        or repair
        or not attempt.external_may_exist
        or attempt.state in {"complete", "cancelled"}
        or (attempt.lease_until and attempt.lease_until > now)
    ):
        return False
    selection = await db.get(AcquisitionSelection, attempt.selection_id)
    if not selection:
        return False
    try:
        from app.domain.acquisition_selection import configuration_current
        from app.domain.download_repairs import accepted_configuration

        return not await configuration_current(
            db,
            selection,
            committed=True,
            configuration=await accepted_configuration(db, selection),
            require_enabled=False,
        )
    except (HTTPException, AttributeError, KeyError, TypeError):
        return False


def projection_page(matches: list[bool], *, cursor: int, limit: int, budget: int):
    """Indexes that fit on one filter page, and the candidate cursor for the next page.

    The cursor counts candidate rows, including ones whose chip does not match. Scanning
    stops once the page is full or the budget is spent, so a long history is not projected
    just to count it.
    """
    kept: list[int] = []
    index = cursor
    examined = 0
    while index < len(matches) and len(kept) < limit and examined < budget:
        if matches[index]:
            kept.append(index)
        index += 1
        examined += 1
    return kept, index if index < len(matches) else None


async def tab_cards_for(db, user, listing, status, order=None) -> list:
    """Every card a (possibly searched) filtered listing keeps, by the chip."""
    cards, offset = [], 0
    order = order or [AcquisitionIntent.created_at.desc(), AcquisitionIntent.id]
    # PostgreSQL compiles these many-branched filters for seconds and runs them in
    # milliseconds; this transaction only runs them.
    await db.execute(text("SET LOCAL jit = off"))
    ordered = listing.order_by(*order)
    while True:
        rows = (await db.scalars(ordered.offset(offset).limit(50))).all()
        if not rows:
            return cards
        related = await _request_relations(db, rows)
        for intent in rows:
            try:
                card = await view(db, user, intent, related=related[intent.id])
            except Exception:
                logger.exception("Skipped request %s while counting", intent.id)
                continue
            if _matches_card(card, status):
                cards.append(card)
        offset += len(rows)


async def _library_total(db, user, listing) -> int:
    """How many requests the In library list keeps.

    A verified copy is stored on the request and re-evaluated by every sync and every five
    minutes, so the many finished requests are counted in the database; only those that have
    a possible copy but are not marked yet are read as cards.
    """
    settled = [
        _stored_satisfied(),
        exists(_active_reasons(AcquisitionReason.approval_status == "approved")),
        ~exists(_active_reasons(AcquisitionReason.approval_status == "pending")),
    ]
    stored = select(func.count()).select_from(listing.where(*settled).subquery())
    rest = listing.where(~_stored_satisfied())
    return (await db.scalar(stored) or 0) + len(await tab_cards_for(db, user, rest, "library"))


async def _projected_page(db, user, listing, counted, order, status, offset, limit):
    """Keep a filter page on the chip, and resume later instead of projecting every row."""
    if status in ADMIN_LISTS:
        # T44: the few open requests are classified together, so the page, its total and
        # the menu's number are one result.
        cards = await tab_cards_for(db, user, listing, status, order)
        return RequestPage(
            items=cards[offset : offset + limit], total=len(cards), offset=offset, limit=limit
        )
    cursor = offset
    kept: list[RequestView] = []
    exhausted = False
    while len(kept) < limit and cursor - offset < _FILTER_SCAN_LIMIT:
        remaining = _FILTER_SCAN_LIMIT - (cursor - offset)
        batch_limit = min(20, remaining)
        rows = (await db.scalars(listing.order_by(*order).offset(cursor).limit(batch_limit))).all()
        if not rows:
            exhausted = True
            break
        related = await _request_relations(db, rows)
        flags: list[bool] = []
        cards: list[RequestView | None] = []
        for intent in rows:
            try:
                card = await view(db, user, intent, related=related[intent.id])
            except Exception:
                logger.exception("Skipped request %s while filtering", intent.id)
                card = None
            matched = card is not None and _matches_card(card, status)
            flags.append(matched)
            cards.append(card if matched else None)
        indexes, next_in_batch = projection_page(
            flags, cursor=0, limit=limit - len(kept), budget=remaining
        )
        for index in indexes:
            card = cards[index]
            if card is not None:
                kept.append(card)
        if next_in_batch is None:
            cursor += len(rows)
            if len(rows) < batch_limit:
                exhausted = True
                break
            continue
        cursor += next_in_batch
        break
    next_offset = None if exhausted or cursor <= offset else cursor
    exact = exhausted and offset == 0
    # T43: the list's total is its tab's count (the same cards), never an estimate.
    total = (
        len(kept)
        if exact
        else await _library_total(db, user, listing)
        if status == "library"
        else len(await tab_cards_for(db, user, listing, status))
    )
    return RequestPage(
        items=kept,
        total=total,
        offset=offset,
        limit=limit,
        next_offset=next_offset,
        total_bounded=not exact,
    )


async def _request_relations(db, intents):
    """Read display-only reasons/targets once for this bounded page, never cache authority."""
    related = {intent.id: ([], {}) for intent in intents}
    if not related:
        return related
    for reason in await db.scalars(
        select(AcquisitionReason)
        .where(AcquisitionReason.intent_id.in_(related))
        .order_by(AcquisitionReason.created_at, AcquisitionReason.id)
    ):
        related[reason.intent_id][0].append(reason)
    for target in await db.scalars(
        select(AcquisitionTarget).where(AcquisitionTarget.intent_id.in_(related))
    ):
        related[target.intent_id][1][target.slot] = target
    from app.domain.wanted_research import last_searched

    # Display only, for this page: when each request was last searched (T19-2).
    db.info[SEARCH_DATES] = (set(related), await last_searched(db, list(related)))
    db.info.pop(OPEN_REQUESTS, None)
    return related


async def view(db, user, intent, *, related=None):
    # Refresh only the display projection here; dispatch must evaluate under the work lock.
    spec = RequestSpec.model_validate(intent.specification)
    reasons, saved_targets = (
        related if related is not None else (await _request_relations(db, [intent]))[intent.id]
    )
    active = any(reason.active and reason.approval_status == "approved" for reason in reasons)
    pending = any(reason.active and reason.approval_status == "pending" for reason in reasons)
    declined = any(reason.active and reason.approval_status == "declined" for reason in reasons)
    approval = approval_of(reasons)
    owner = await db.get(User, intent.owner_id)
    can_dispatch = has(user, MANAGE_REQUESTS) and auto_approves(user, spec)
    # D8 option 2: an approved request downloads as its owner; nobody starts it by hand.
    can_start_download = can_dispatch and approval == "pending"
    descriptions = []
    work_title = "Unavailable book"
    work = None
    can_open_book = False
    searching_now = False  # a search for this request is running (T22: no Search now)
    # T23 (C2): slots with a release chosen or a download in progress or in review
    # are not waiting; Search now is never offered for them, whoever views the request.
    selected_slots: set[str] = set()
    try:
        if user.role == "viewer":
            raise HTTPException(403, "Read-only account")
        work = await validate_request(
            db, user, intent.work_id, spec, check_version_constraints=False
        )
        work_title = work.title
        can_open_book = True
        for medium in ("ebook", "audio"):
            version_id = getattr(spec, medium + "_version_id")
            if version_id:
                version = await db.get(Version, version_id)
                if not version:
                    descriptions.append("Selected version")
                    continue
                descriptors = [
                    version.title,
                    ", ".join(version.narrators or []),
                    str(version.publication_year) if version.publication_year else None,
                ]
                descriptions.append(
                    " · ".join(value for value in descriptors if value) or "Selected version"
                )
        # Status follows the requester's libraries. An approver can see other
        # libraries, and those copies do not satisfy someone else's request.
        targets = [
            TargetView(**item) for item in await assess(db, owner or user, intent.work_id, spec)
        ]
        for target in targets:
            if not active:
                if pending:
                    target.state, target.message = "paused", PENDING_MESSAGE
                elif declined:
                    target.state, target.message = "cancelled", "Request declined"
                else:
                    target.state, target.message = "cancelled", "No active request reasons"
            elif target.state == "wanted":
                # D8 option 2 and item 2 (2026-12-14): every wanted request is
                # searched for and downloaded as its owner; only an administrator chooses
                # a release by hand, as the review fallback.
                if user.role == "admin" and intent.owner_id == user.id:
                    # The administrator keeps the Release action as the review fallback,
                    # but the text never asks anyone to pick a release (T19-2).
                    target.next_action = "search"
                    target.message = "Wanted; it is searched for and downloaded automatically."
                else:
                    target.next_action = "none"
                    target.message = (
                        "Wanted; it is searched for and downloaded automatically."
                        if owner and auto_approves(owner, spec)
                        else "Approved; it is searched for and downloaded automatically."
                    )
                selection = await db.scalar(
                    select(AcquisitionSelection)
                    .join(
                        AcquisitionTarget,
                        AcquisitionTarget.reservation_id == AcquisitionSelection.reservation_id,
                    )
                    .where(
                        AcquisitionTarget.intent_id == intent.id,
                        AcquisitionTarget.slot == target.slot,
                        AcquisitionSelection.state.in_(["prepared", "committed"]),
                    )
                )
                if selection:
                    selected_slots.add(target.slot)
                    target.next_action = "none"
                    from app.domain.acquisition import committed_message

                    target.message = (
                        await committed_message(db, selection_id=selection.id)
                        if selection.state == "committed"
                        else "Release selected; download has not started"
                    )
                    if selection.owner_id == user.id:
                        target.source_artifact_id = selection.artifact_id
                        target.next_action = (
                            "downloads"
                            if selection.state == "committed" or user.role != "admin"
                            else "selected-release"
                        )
                else:
                    quick = await db.scalar(
                        select(Operation)
                        .where(
                            Operation.owner_id == intent.owner_id,
                            Operation.kind == "acquisition.quick-add",
                            Operation.payload["intent_id"].astext == str(intent.id),
                        )
                        .order_by(Operation.created_at.desc())
                        .limit(1)
                    )
                    if quick and quick.status in {"queued", "running", "held"}:
                        target.message = quick.message
                    if quick and quick.status in {"queued", "running"}:
                        searching_now = True
                    if quick and quick.status == "held" and quick.payload.get("covered"):
                        # T44: another request for this book is searching or downloading it.
                        target.selection_status = "waiting"
                    selected = await db.scalar(
                        select(Operation)
                        .where(
                            Operation.owner_id == intent.owner_id,
                            Operation.kind == "acquisition.auto-select",
                            Operation.payload["command"]["intent_id"].astext == str(intent.id),
                            Operation.payload["command"]["slot"].astext == target.slot,
                        )
                        .order_by(Operation.created_at.desc(), Operation.id.desc())
                        .limit(1)
                    )
                    if selected and (not quick or selected.created_at >= quick.created_at):
                        from app.domain import waiting_release
                        from app.domain.release_download_status import selection_feedback

                        target.selection_status = selected.status
                        target.message = selection_feedback(selected)[0]
                        if waiting_release.found_nothing(selected):
                            (
                                target.selection_status,
                                target.message,
                            ) = await waiting_release.waiting_view(
                                db,
                                intent.work_id,
                                target.slot,
                                selected,
                                await last_search(db, intent.id),
                                admin=user.role == "admin",
                            )
                            target.details = await waiting_release.waiting_details(
                                db,
                                intent.work_id,
                                target.slot,
                                selected,
                                await last_search(db, intent.id),
                                admin=user.role == "admin",
                            )
                        if selected.status in {"queued", "running"}:
                            target.next_action = "none"
                    latest = (
                        selected
                        if selected and (not quick or selected.created_at >= quick.created_at)
                        else quick
                    )
                    if latest is not None and (target.message or "").startswith(NONE_QUALIFIED):
                        # T21-1 (D8) and T22 (2026-12-18): no release names and no pick;
                        # every viewer sees why it waits in plain words, and when it is
                        # searched again. Administrators see each release on the book page.
                        from app.domain import waiting_release

                        (
                            target.selection_status,
                            target.message,
                        ) = await waiting_release.waiting_view(
                            db,
                            intent.work_id,
                            target.slot,
                            latest,
                            await last_search(db, intent.id),
                            admin=user.role == "admin",
                        )
                        target.details = await waiting_release.waiting_details(
                            db,
                            intent.work_id,
                            target.slot,
                            latest,
                            await last_search(db, intent.id),
                            admin=user.role == "admin",
                        )
                        # T23-2 (2026-12-19): D8 stays; administrators may choose.
                        target.can_choose_release = user.role == "admin" and latest is selected
                    if target.message.endswith("searched for and downloaded automatically."):
                        # T19-2: nothing more specific to say; give the search dates.
                        target.message += " " + await search_dates(db, intent.id)
            else:
                target.next_action = "book"
        if owner and owner.id != user.id:
            for target in targets:
                if target.message == "Already available in your library":
                    target.message = (
                        f"{status_name('library')}: this account already has it"
                        if user.id == intent.owner_id
                        else "Already in the requester's library"
                    )
    except HTTPException:
        can_open_book = False
        targets = [
            TargetView(slot=slot, state="paused", message="Request access needs attention")
            for slot in spec.slots()
        ]
    for target in targets:
        saved = saved_targets.get(target.slot)
        if saved and saved.quota_waiting and target.state != "satisfied":
            target.state, target.message, target.next_action = "paused", saved.message, "none"
        await _decorate_target(db, user, intent, target, row=saved)
        # T25-5: after the decoration, which sets the held import's hold and inspection
        # (the link was missing because the hold did not exist yet here).
        file_review_for(target, user)
        member_view(target, user)
    from app.domain.request_presentation import series_cover, series_progress

    for target in targets:
        await series_progress(db, intent, reasons, target, admin=user.role == "admin")
    work_id = intent.work_id
    cover_url = None
    authors: list[str] = []
    if work is None:
        try:
            work = await canonical_work(db, intent.work_id)
        except HTTPException:
            work = None
    if work is not None:
        work_id = work.id
        if can_open_book:
            cover_url = await series_cover(db, intent.owner_id, work)
            authors = [author for author in (work.authors or []) if isinstance(author, str)]
    also_waiting = []
    if user.role == "admin" and any(target.state == "wanted" for target in targets):
        from app.domain.duplicate_books import twins_among
        from app.domain.wanted_research import open_requests

        # Display only: the open requests are read once for a page of cards.
        shared = db.info.get(OPEN_REQUESTS) if related is not None else None
        if shared is None:
            shared = await open_requests(db)
            if related is not None:
                db.info[OPEN_REQUESTS] = shared
        for twin in await twins_among(db, intent, shared):
            twin_owner = await db.get(User, twin.owner_id)
            also_waiting.append(
                f"{twin_owner.display_name if twin_owner else 'Someone'} ({str(twin.id)[:8]})"
            )
    card = RequestView(
        id=intent.id,
        also_waiting=also_waiting,
        work_id=work_id,
        work_title=work_title,
        owner_name=owner.display_name if owner else "",
        can_open_book=can_open_book,
        can_decide=has(user, MANAGE_REQUESTS) and approval == "pending",
        can_start_download=can_start_download,
        can_withdraw=intent.owner_id == user.id
        and any(target.state != "satisfied" for target in targets),
        # The endpoint rechecks everything and says why when it refuses.
        can_search_now=(intent.owner_id == user.id or user.role == "admin")
        and not searching_now
        and approval == "approved"
        and active
        and any(
            target.state == "wanted"
            and target.slot not in selected_slots
            and not target.needs_review
            and not target.attempt_id
            and target.next_action not in {"downloads", "selected-release"}
            and target.selection_status not in {"queued", "running"}
            for target in targets
        ),
        approval_status=approval,
        cover_url=cover_url,
        authors=authors,
        created_at=intent.created_at,
        specification=spec,
        release_policy=intent.release_policy,
        description="; ".join(
            descriptions
            + (["Language: " + spec.language] if spec.language else [])
            + (["Standalone copy"] if spec.standalone else [])
        )
        or "Any acceptable version",
        targets=targets,
        reasons=[
            ReasonView(
                id=reason.id,
                kind=reason.kind,
                active=reason.active,
                list_id=reason.list_id,
                approval_status=reason.approval_status,
                decision_note=reason.decision_note,
                release_policy=reason.release_policy,
                label=await _reason_label(db, user, intent, owner, reason),
            )
            for reason in reasons
        ],
    )
    for target in card.targets:
        target.status = _chip(card, target)
    return card


async def _reason_label(db, user, intent, owner, reason) -> str:
    if reason.kind == "series":
        return await _series_label(db, reason)
    if reason.kind == "manual" and intent.owner_id == user.id:
        return "Your request"
    if reason.kind == "manual":
        return (owner.display_name if owner else "Someone") + " requested this"
    name = await db.scalar(select(BookList.name).where(BookList.id == reason.list_id))
    return name or "Former list"


async def _series_label(db, reason) -> str:
    try:
        operation = await db.get(Operation, UUID(str(reason.reference)))
        name = operation.payload["series"]["name"] if operation and operation.payload else None
    except (AttributeError, KeyError, TypeError, ValueError):
        name = None
    if not isinstance(name, str) or not name.strip():
        return "Series"
    return "Series: " + name


class QuickAddInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_id: UUID
    specification: RequestOptions = Field(default_factory=RequestOptions)


@router.post("/quick-add", response_model=QuickAddView, status_code=202)
async def quick_add(
    body: QuickAddInput,
    user: Member,
    db: Database,
    idempotency_key: str = Header(min_length=8, max_length=160),
):
    from app.domain.quick_add import begin

    operation = await begin(db, user, body.work_id, body.specification, idempotency_key)
    await db.flush()
    await db.refresh(operation)
    response = await quick_add_view(db, operation)
    await db.commit()
    return response


@router.get("/quick-add/latest/{work_id}", response_model=QuickAddView | None)
async def latest_quick_add(work_id: UUID, user: Member, db: Database):
    from app.domain.quick_add import KIND, repair

    operation = await db.scalar(
        select(Operation)
        .where(
            Operation.owner_id == user.id,
            Operation.kind == KIND,
            Operation.payload["command"]["work_id"].astext == str(work_id),
        )
        .order_by(Operation.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if operation:
        intent_id = operation.payload.get("intent_id")
        if intent_id and not await db.scalar(
            select(AcquisitionReason.id)
            .join(AcquisitionIntent)
            .where(
                AcquisitionReason.intent_id == UUID(intent_id),
                AcquisitionIntent.owner_id == user.id,
                AcquisitionReason.active.is_(True),
            )
            .limit(1)
        ):
            # Keep the receipt in history, but a withdrawn request has no book-page action.
            return None
        if intent_id and operation.status not in {"queued", "running"}:
            intent = await db.get(AcquisitionIntent, UUID(intent_id))
            if intent and intent.owner_id == user.id:
                targets = await assess(
                    db, user, intent.work_id, RequestSpec.model_validate(intent.specification)
                )
                if targets and all(target["state"] == "satisfied" for target in targets):
                    # Dispatch completion is not library confirmation. Retire the
                    # banner only once every requested format has a verified copy.
                    return None
        if intent_id and operation.status in {"held", "failed"}:
            covered = exists().where(
                AcquisitionSelection.target_id == AcquisitionTarget.id,
                AcquisitionSelection.state.in_(["committed", "fulfilled"]),
            )
            outstanding = await db.scalar(
                select(AcquisitionTarget.id)
                .where(
                    AcquisitionTarget.intent_id == UUID(intent_id),
                    AcquisitionTarget.state.not_in(["satisfied", "cancelled"]),
                    ~covered,
                )
                .limit(1)
            )
            if not outstanding:
                # A later source selection supersedes this old quick-add failure.
                return None
        await repair(db, operation)
        await db.commit()
        await db.refresh(operation)
        return await quick_add_view(db, operation)
    return None


@router.post("/preview", response_model=PreviewView)
async def preview(body: RequestInput, user: CurrentUser, db: Database):
    specification, profile = await resolve(
        db, user, body.specification, body.reason, body.release_preferences
    )
    await validate_request(db, user, body.work_id, specification, body.reason)
    expansion = None
    if profile.preferences.effective_series_scope == "complete_series":
        from app.domain.list_series import plan

        expansion = await plan(db, user, (await canonical_work(db, body.work_id)).id)
    return PreviewView(
        existing_copies=await existing_copy_hints(db, user, body.work_id, specification),
        specification=specification,
        release_policy=profile,
        series_scope=expansion,
        targets=[
            TargetView(**item)
            for item in await assess(
                db,
                user,
                body.work_id,
                specification,
            )
        ],
    )


@router.post("", response_model=SubmittedView, status_code=202)
async def create(
    body: RequestInput,
    user: Member,
    db: Database,
    idempotency_key: str = Header(min_length=8, max_length=200),
):
    intent, operation = await submit(
        db,
        user,
        body.work_id,
        body.specification,
        body.reason,
        idempotency_key,
        preference_choice=body.release_preferences,
        expected_preference_revision=body.expected_preference_revision,
    )
    response = SubmittedView(
        request=await view(db, user, intent), operation=OperationView.model_validate(operation)
    )
    await db.commit()
    return response


class RequestCounts(BaseModel):
    pending: int = 0
    downloading: int = 0
    # T44: the administrator's menu. ``attention`` is the sum of
    # pending, waiting, stuck and review; the others are numbers of their own.
    waiting: int = 0
    stuck: int = 0
    review: int = 0
    attention: int = 0
    library: int = 0
    declined: int = 0
    withdrawn: int = 0
    # T44.1: the Active tab, every request with an active reason.
    all: int = 0
    # A member's sidebar number: the count of the tab its link opens (``sidebar_status``).
    active: int = 0
    sidebar_status: str = "downloading"


PROJECTED = {"library", "downloading", *ADMIN_LISTS}


def _tab_listing(user, status):
    """The exact statement ``GET /api/requests?status=…`` lists (no search, no paging)."""
    where = []
    if not has(user, MANAGE_REQUESTS):
        where.append(AcquisitionIntent.owner_id == user.id)
    where.extend(_status_filters(status))
    return select(AcquisitionIntent).where(*where)


async def tab_cards(db, user, status) -> list:
    """T43: every card of a tab, by the list's own filter and chip
    (the count and the list come from this one path)."""
    return await tab_cards_for(db, user, _tab_listing(user, status), status)


async def tab_total(db, user, status) -> int:
    if status == "all":
        listing = select(AcquisitionIntent.id).where(exists(_active_reasons()))
        if not has(user, MANAGE_REQUESTS):
            listing = listing.where(AcquisitionIntent.owner_id == user.id)
        return await db.scalar(select(func.count()).select_from(listing.subquery())) or 0
    if status not in PROJECTED:
        counted = select(func.count()).select_from(_tab_listing(user, status).subquery())
        return await db.scalar(counted) or 0
    if status == "library":
        return await _library_total(db, user, _tab_listing(user, status))
    return len(await tab_cards(db, user, status))


async def attention_lines(db, user) -> dict[str, int]:
    """The number of each Needs attention line, from one reading of that list."""
    lines = dict.fromkeys(ATTENTION_LINES, 0)
    for card in await tab_cards(db, user, "attention"):
        lines[_attention_line(card)] += 1
    return lines


@router.get("/counts", response_model=RequestCounts)
async def request_counts(user: CurrentUser, db: Database):
    """Each number is the total of the list its tab opens (T43)."""
    counts = RequestCounts(downloading=await tab_total(db, user, "downloading"))
    if user.role == "admin":
        lines = await attention_lines(db, user)
        for name, number in lines.items():
            setattr(counts, name, number)
        counts.attention = sum(lines.values())
        for name in ("all", "library", "declined", "withdrawn"):
            setattr(counts, name, await tab_total(db, user, name))
        counts.sidebar_status = "attention"
    else:
        counts.pending = await tab_total(db, user, "pending")
        # Approvers see what waits for them; members see their downloads.
        counts.sidebar_status = "pending" if has(user, MANAGE_REQUESTS) else "downloading"
    counts.active = getattr(counts, counts.sidebar_status)
    return counts


class AttentionCounts(BaseModel):
    held_downloads: int = 0
    review: int = 0
    waiting: int = 0
    paused: int = 0
    total: int = 0
    complete: bool = True


@router.get("/attention", response_model=AttentionCounts)
async def request_attention(user: CurrentUser, db: Database):
    """Admin bar: the Needs attention list's own cards, by kind. ``total`` stays held
    downloads + review (T25-6: waiting requests do not raise the bar); the Needs attention
    tab shows the whole list's count from /counts."""
    if user.role != "admin":
        raise HTTPException(403, "Only administrators see requests that need attention")
    counts = AttentionCounts()
    for card in await tab_cards(db, user, "attention"):
        kind = _attention_kind(card)
        if kind == "held":
            counts.held_downloads += 1
        elif kind in {"review", "waiting", "paused"}:
            setattr(counts, kind, getattr(counts, kind) + 1)
    counts.total = counts.held_downloads + counts.review
    return counts


@router.get("", response_model=RequestPage)
async def all_requests(
    user: CurrentUser,
    db: Database,
    work_id: UUID | None = None,
    active_only: bool = False,
    pending_only: bool = False,
    download_ready: bool = False,
    mine: bool = False,
    status: RequestStatus | None = None,
    sort: Literal["newest", "title"] = "newest",
    q: str = Query(default="", max_length=300),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
):
    if pending_only and download_ready:
        raise HTTPException(422, "Choose either waiting requests or downloads")
    if status and (pending_only or download_ready):
        raise HTTPException(422, "Choose one request filter")
    if (pending_only or download_ready) and not has(user, MANAGE_REQUESTS):
        raise HTTPException(403, "You cannot review requests")
    if status in ADMIN_LISTS and user.role != "admin":
        raise HTTPException(403, "You cannot review imports")
    if download_ready:
        modes = _download_modes(user)
        if modes == []:
            return RequestPage(items=[], total=0, offset=offset, limit=limit)
        where = _ready_for_download()
        if modes is not None:
            where.append(
                func.coalesce(AcquisitionIntent.specification["mode"].astext, "").in_(modes)
            )
    elif pending_only:
        where = [exists(_active_reasons(AcquisitionReason.approval_status == "pending"))]
    else:
        where = []
        if mine or not has(user, MANAGE_REQUESTS):
            where.append(AcquisitionIntent.owner_id == user.id)
        if status:
            where.extend(_status_filters(status))
    if active_only:
        where.append(exists(_active_reasons()))
    if work_id:
        where.append(AcquisitionIntent.work_id.in_(family_ids(work_id)))
    if q.strip():
        mapping = canonical_map()
        searchable = aliased(Work)
        where.append(
            exists(
                select(searchable.id)
                .join(mapping, mapping.c.work_id == searchable.id)
                .where(mapping.c.origin_id == AcquisitionIntent.work_id)
                .where(
                    or_(
                        searchable.title.icontains(q.strip(), autoescape=True),
                        cast(searchable.authors, String).icontains(q.strip(), autoescape=True),
                    )
                )
            )
        )
    order = (
        [_title_sort().asc(), AcquisitionIntent.id]
        if sort == "title"
        else [AcquisitionIntent.created_at.desc(), AcquisitionIntent.id]
    )
    listing = select(AcquisitionIntent)
    counted = select(func.count()).select_from(AcquisitionIntent)
    if where:
        listing = listing.where(*where)
        counted = counted.where(*where)
    if status in PROJECTED:
        return await _projected_page(db, user, listing, counted, order, status, offset, limit)
    intents = (await db.scalars(listing.order_by(*order).offset(offset).limit(limit))).all()
    total = await db.scalar(counted)
    related = await _request_relations(db, intents)
    return RequestPage(
        items=[await view(db, user, intent, related=related[intent.id]) for intent in intents],
        total=total or 0,
        offset=offset,
        limit=limit,
    )


class BulkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["retry", "approve", "choose-next", "reject-release", "remove"]
    request_ids: list[UUID] = Field(min_length=1, max_length=500)


class BulkItem(BaseModel):
    id: UUID
    ok: bool
    message: str


class BulkResult(BaseModel):
    done: int
    refused: int
    items: list[BulkItem]


@router.post("/bulk", response_model=BulkResult)
async def bulk(body: BulkInput, admin: Admin, db: Database):
    """T43: one action on one, several or all selected requests.
    Each request goes through its single-item path; a refusal never stops the others."""
    from app.domain import bulk_actions

    items = []
    for intent_id in dict.fromkeys(body.request_ids):
        try:
            async with db.begin_nested():
                message = await bulk_actions.apply(db, admin, body.action, intent_id, view)
            items.append(BulkItem(id=intent_id, ok=True, message=message))
        except HTTPException as error:
            detail = error.detail if isinstance(error.detail, str) else "Refused"
            items.append(BulkItem(id=intent_id, ok=False, message=detail))
    db.add(
        AuditEvent(
            actor_id=admin.id,
            action="acquisition.bulk",
            detail={
                "action": body.action,
                "done": [str(i.id) for i in items if i.ok],
                "refused": [str(i.id) for i in items if not i.ok],
            },
        )
    )
    await db.commit()
    done = sum(item.ok for item in items)
    return BulkResult(done=done, refused=len(items) - done, items=items)


@router.get("/{intent_id}", response_model=RequestView)
async def request_detail(intent_id: UUID, user: CurrentUser, db: Database):
    return await view(db, user, await readable_intent(db, user, intent_id))


class DecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["approved", "declined"]
    note: str | None = Field(default=None, max_length=300)
    download: bool = False
    expected_status: Literal["pending", "approved", "declined"]


class DecisionView(BaseModel):
    request: RequestView
    download_started: bool
    download_message: str | None = None


class FoundRelease(BaseModel):
    result_id: UUID
    source: str
    title: str
    reasons: list[str]
    can_choose: bool


class FoundReleasesView(BaseModel):
    # ready: choose one; expired: search again first; running: a search is running.
    state: Literal["ready", "expired", "running", "none"]
    searched_at: datetime | None = None
    items: list[FoundRelease]


class ChooseReleaseInput(BaseModel):
    slot: str = Field(pattern="^(ebook|audio|either)$")
    result_id: UUID


class ChooseReleaseView(BaseModel):
    request: RequestView
    operation_id: UUID
    message: str


class SearchNowView(BaseModel):
    request: RequestView
    operation_id: UUID
    message: str


@router.post("/{intent_id}/search", response_model=SearchNowView, status_code=202)
async def search_now(intent_id: UUID, user: CurrentUser, db: Database):
    """T22 (2026-12-18): search a waiting request now, as its owner; owner or
    administrator. The automatic schedule restarts from this search."""
    from app.domain import wanted_research

    intent, operation = await wanted_research.search_now(db, user, intent_id)
    await db.flush()
    response = SearchNowView(
        request=await view(db, user, intent),
        operation_id=operation.id,
        message="Searching now. The result shows here when the search finishes.",
    )
    await db.commit()
    return response


@router.get("/{intent_id}/releases/{slot}", response_model=FoundReleasesView)
async def found_releases(intent_id: UUID, slot: str, admin: Admin, db: Database):
    """T23-2: releases the owner's last search found, each with why it was not chosen."""
    from app.domain import admin_pick

    return FoundReleasesView(**await admin_pick.releases(db, admin, intent_id, slot))


@router.post("/{intent_id}/releases", response_model=ChooseReleaseView, status_code=202)
async def choose_release(intent_id: UUID, body: ChooseReleaseInput, admin: Admin, db: Database):
    """T23-2: an administrator downloads one found release for the request, as its owner,
    through the normal selection run and import checks (D8: members never pick)."""
    from app.domain import admin_pick

    intent, operation = await admin_pick.choose(db, admin, intent_id, body.slot, body.result_id)
    await db.flush()
    response = ChooseReleaseView(
        request=await view(db, admin, intent),
        operation_id=operation.id,
        message="Downloading the chosen release for this request. Its progress shows here.",
    )
    await db.commit()
    return response


@router.post("/{intent_id}/decision", response_model=DecisionView)
async def decision(
    intent_id: UUID,
    body: DecisionInput,
    user: CurrentUser,
    db: Database,
    idempotency_key: str = Header(min_length=8, max_length=200),
):
    from app.domain.request_approvals import decide

    intent, started, message = await decide(
        db,
        user,
        intent_id,
        body.status,
        body.note,
        body.download,
        body.expected_status,
        idempotency_key,
    )
    response = DecisionView(
        request=await view(db, user, intent),
        download_started=started,
        download_message=message,
    )
    await db.commit()
    return response


@router.delete("/{intent_id}/reasons/{reason_id}", response_model=RequestView)
async def cancel_reason(intent_id: UUID, reason_id: UUID, user: Member, db: Database):
    intent = await owned_intent(db, user, intent_id)
    await acquisition_lock(db, intent.work_id)
    reason = await db.scalar(
        select(AcquisitionReason)
        .where(
            AcquisitionReason.id == reason_id,
            AcquisitionReason.intent_id == intent_id,
        )
        .execution_options(populate_existing=True)
    )
    if not reason:
        raise HTTPException(404, "Request reason not found")
    reason.active = False
    await db.flush()
    await evaluate(db, user, intent)
    db.add(AuditEvent(actor_id=user.id, action="acquisition.reason.cancelled", entity_id=reason.id))
    response = await view(db, user, intent)
    await db.commit()
    return response
