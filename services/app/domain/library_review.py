"""Library items for an admin to review: unmatched books and records BiblioHound could not read."""

from sqlalchemy import and_, func, not_, or_, select, union_all
from sqlalchemy.dialects.postgresql import array

from app.adapters.audiobookshelf import IDENTITY_ISSUES
from app.db.models import Library, LibraryAsset, LibraryReadIssue, ProviderObject

# Gone from the library, so there is nothing left to link.
CLOSED_STATES = ("missing-confirmed", "intentionally-removed")
NEEDS_MATCHING = LibraryAsset.match_status == "needs-review"
HAS_READ_ISSUES = func.jsonb_array_length(LibraryAsset.read_issues) > 0
# A lost title or author can hold matching. Other unreadable fields are only missing details.
HAS_IDENTITY_ISSUES = LibraryAsset.read_issues.has_any(array(sorted(IDENTITY_ISSUES)))
DETAILS_ONLY = and_(HAS_READ_ISSUES, not_(HAS_IDENTITY_ISSUES))
# T44.1: every item is in exactly one tab, the first of these that holds, so the
# three numbers add up to All. An unreadable title or author comes first: an item cannot
# be matched well before the library shows them.
IN_READ_ISSUE = HAS_IDENTITY_ISSUES
IN_NEEDS_MATCHING = and_(NEEDS_MATCHING, not_(HAS_IDENTITY_ISSUES))
IN_DETAILS = and_(DETAILS_ONLY, not_(NEEDS_MATCHING))
IN_REVIEW = or_(NEEDS_MATCHING, HAS_READ_ISSUES)


def review_kind(asset) -> str:
    """The one tab of an item in Library review, by the rules above."""
    if IDENTITY_ISSUES.intersection(asset.read_issues or []):
        return "read-issue"
    return "needs-matching" if asset.match_status == "needs-review" else "details"


def open_assets(kind: str | None = None, reason: str | None = None):
    condition = {
        "needs-matching": IN_NEEDS_MATCHING,
        "read-issue": IN_READ_ISSUE,
        "details": IN_DETAILS,
    }.get(kind, IN_REVIEW)
    if reason:
        condition = and_(IN_REVIEW, LibraryAsset.read_issues.contains([reason]))
    return (
        select(LibraryAsset)
        .join(Library, Library.id == LibraryAsset.library_id)
        .where(Library.accessible, LibraryAsset.state.not_in(CLOSED_STATES), condition)
    )


def open_read_issues(reason: str | None = None):
    query = (
        select(LibraryReadIssue)
        .join(Library, Library.id == LibraryReadIssue.library_id)
        .where(Library.accessible, LibraryReadIssue.resolved_at.is_(None))
    )
    return query.where(LibraryReadIssue.reasons.contains([reason])) if reason else query


async def review_counts(db, library_ids=None) -> dict[str, int]:
    assets, issues = open_assets(), open_read_issues()
    if library_ids is not None:
        assets = assets.where(LibraryAsset.library_id.in_(library_ids))
        issues = issues.where(LibraryReadIssue.library_id.in_(library_ids))

    matching, unread_assets, details = (
        await db.execute(
            assets.with_only_columns(
                func.count().filter(IN_NEEDS_MATCHING),
                func.count().filter(IN_READ_ISSUE),
                func.count().filter(IN_DETAILS),
            )
        )
    ).one()
    unread_items = await db.scalar(select(func.count()).select_from(issues.subquery()))
    return {
        "total": matching + unread_assets + details + unread_items,
        "needs_matching": matching,
        "read_issues": unread_assets + unread_items,
        "details": details,
    }


async def reason_counts(db, library_ids) -> list[tuple[str, int]]:
    asset_reasons = (
        open_assets()
        .where(HAS_READ_ISSUES, LibraryAsset.library_id.in_(library_ids))
        .with_only_columns(func.jsonb_array_elements_text(LibraryAsset.read_issues).label("reason"))
    )
    item_reasons = (
        open_read_issues()
        .where(LibraryReadIssue.library_id.in_(library_ids))
        .with_only_columns(func.jsonb_array_elements_text(LibraryReadIssue.reasons).label("reason"))
    )
    reasons = union_all(asset_reasons, item_reasons).subquery()
    rows = await db.execute(
        select(reasons.c.reason, func.count().label("count"))
        .group_by(reasons.c.reason)
        .order_by(func.count().desc(), reasons.c.reason)
        .limit(20)
    )
    return [(row.reason, row.count) for row in rows]


def review_message(counts: dict[str, int]) -> str:
    total = counts["total"]
    if not total:
        return ""
    return f". {total} {'item' if total == 1 else 'items'} in Library review"


async def explain(db, asset) -> tuple[bool, str, str]:
    """(leaves review by itself, why it is there, what the next sync does), read-only.

    Asked of the item as the last sync saw it, with the sync's own decision (T44).
    """
    from app.adapters.audiobookshelf import ABSItem
    from app.domain import identity
    from app.domain.book_identity import library_choice
    from app.domain.catalog_titles import display_title, parse_title_labels
    from app.domain.work_graph import canonical_work
    from app.importing.imported_copies import still_imported

    if review_kind(asset) == "details":
        return (
            False,
            f"the library's {', '.join(asset.read_issues)} could not be read",
            "stays until the library shows readable values; the book itself is matched",
        )
    if asset.match_status != "needs-review" or IDENTITY_ISSUES.intersection(asset.read_issues):
        return (
            False,
            f"the library's {', '.join(asset.read_issues) or 'data'} could not be read",
            "stays until the library shows a readable title and author",
        )
    if asset.containment:
        return False, "a collection whose books are not settled", "stays until it is reviewed"
    library = await db.get(Library, asset.library_id)
    link = await db.scalar(
        select(ProviderObject).where(
            ProviderObject.provider.in_(
                [f"{kind}:{library.integration_id}" for kind in ("abs", "grimmory")]
            ),
            ProviderObject.kind == f"item:{asset.medium}",
            ProviderObject.external_id == asset.external_id,
        )
    )
    try:
        item = ABSItem.model_validate(asset.metadata_snapshot or {})
    except ValueError:
        return False, "no readable copy of the library's data is stored", "read again by the sync"
    if link is None or not link.work_id:
        if link is not None and link.manual_lock:
            return (
                False,
                "marked by an administrator as not being a catalog book",
                'stays until it is dismissed ("No catalog match") or matched by hand; '
                "once dismissed it stays dismissed",
            )
        label = display_title(parse_title_labels(item.title).title)
        key = identity.library_key(item.title, item.authors)
        found = await identity._recording_candidates(db, item, key, label)
        chosen = identity._choose(found) or library_choice(item, found) if found else None
        if chosen:
            return True, "not matched yet", f"matched to {chosen.title!r}"
        if found:
            return False, f"{len(found)} catalog books fit it", "stays until one is chosen"
        return True, "not matched yet", "becomes a library book of its own"
    work = await canonical_work(db, link.work_id)
    if await still_imported(db, asset, link, item):
        return True, "BiblioHound imported this copy", f"matched to {work.title!r}"
    decision, why = identity.edition_decision(item, link, work, asset.medium)
    if decision == "review":
        return False, why, f"stays; it was matched to {work.title!r}"
    if decision == "update":
        return True, why, f"matched to {work.title!r}, edition details updated"
    return True, f"an old review mark on {work.title!r}; {why}", "the mark is cleared"
