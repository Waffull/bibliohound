"""Conservative local catalog matching for inspected book groups."""

from typing import Literal
from uuid import UUID

from sqlalchemy import exists, false, or_, select

from app.db.models import (
    Integration,
    Library,
    LibraryAsset,
    ProviderObject,
    Version,
    Work,
    WorkMetadataSource,
)
from app.domain.catalog_titles import display_title_sql
from app.domain.identity import normalized
from app.domain.person_names import authors_agree, credits_request
from app.domain.series_identity import title_with_extra_part
from app.domain.title_matching import request_title_agrees, title_search_variants
from app.domain.work_graph import canonical_work
from app.importing.file_editions import FILE_EDITION_PROVIDER
from app.importing.match_evidence import (
    MatchEvidence,
    catalog_identifiers,
    group_evidence,
    identifier_matches_sql,
    language_key,
)
from app.importing.naming import StrictModel, fingerprint
from app.importing.versioning import version_revision

MATCHER_VERSION = 9
MAX_CANDIDATES = 50


class MatchCandidate(StrictModel):
    work_id: UUID
    version_id: UUID
    title: str
    authors: list[str]
    version_title: str | None
    medium: str
    narrators: list[str]
    language: str | None
    year: int | None
    identifier_match: bool
    reasons: list[str]
    conflicts: list[str]
    version_revision: str
    work_revision: str


class GroupMatch(StrictModel):
    group_key: str
    status: Literal["matched", "review", "unmatched"]
    message: str
    evidence: MatchEvidence
    candidates: list[MatchCandidate]
    selected_version_id: UUID | None = None
    truncated: bool = False
    revision: str


class MatchPage(StrictModel):
    inspection_revision: str
    grouping_revision: str
    items: list[GroupMatch]
    total: int
    offset: int
    limit: int
    matcher_version: int = MATCHER_VERSION


def usable_version():
    # This endpoint is administrator-only, but withdrawn metadata and unavailable
    # inventory must not become a fresh automatic assertion.
    catalog = exists(
        select(ProviderObject.id)
        .join(WorkMetadataSource)
        .where(
            ProviderObject.version_id == Version.id,
            ProviderObject.kind == "edition",
            WorkMetadataSource.accepted.is_(True),
            WorkMetadataSource.provider.in_(["hardcover", "openlibrary", "audible", "custom"]),
        )
    )
    library = exists(
        select(LibraryAsset.id)
        .join(Library)
        .join(Integration)
        .where(
            LibraryAsset.version_id == Version.id,
            Library.accessible.is_(True),
            Integration.enabled.is_(True),
            LibraryAsset.match_status == "matched",
        )
    )
    # An edition created from a reviewed file is local evidence for the next import.
    recorded = exists(
        select(ProviderObject.id).where(
            ProviderObject.version_id == Version.id,
            ProviderObject.provider == FILE_EDITION_PROVIDER,
            ProviderObject.kind == "edition",
            ProviderObject.match_status == "matched",
        )
    )
    return or_(catalog, library, recorded)


TITLE_AGREES = "Embedded title agrees"
AUTHORS_AGREE = "Embedded authors agree"
AUTHORS_SUBSET_IDENTIFIED = (
    "Embedded authors name the requested book's first author, or another of its authors "
    "with this edition's identifier"
)
PENDING_REVIEW_WAIVED = (
    "A pending catalog metadata review does not block this file: "
    "its edition identifier, title and authors agree"
)


def pending_review_waived(matches, group_id, version_id) -> bool:
    """True when a frozen match for this group waived the pending catalog review."""
    match = (matches or {}).get(str(group_id)) or {}
    return any(
        str(candidate.get("version_id")) == str(version_id)
        and candidate.get("identifier_match")
        and PENDING_REVIEW_WAIVED in (candidate.get("reasons") or [])
        and not candidate.get("conflicts")
        for candidate in match.get("candidates") or []
    )


def candidate_evidence(facts, version, origin, work, needs_review, *, request_match=None):
    expected_ids = {(item.namespace, item.value) for item in facts.identifiers}
    ids = catalog_identifiers(version.identifiers)
    shared = expected_ids & ids
    conflicts, reasons = [], []
    if shared:
        reasons.append("Embedded edition identifier matches")
    unsupported = expected_ids - ids
    if any(namespace == "isbn" for namespace, _ in shared) and not any(
        namespace == "asin" for namespace, _ in ids
    ):
        # T15-3 (2026-12-16): once the ISBN names this edition, an ASIN the catalog
        # does not list is a retail listing id, not a different edition. A catalog ASIN that
        # differs, or an ISBN the catalog lacks, still conflicts.
        unsupported = {item for item in unsupported if item[0] != "asin"}
    if unsupported:
        conflicts.append("Catalog identifiers do not support all embedded assertions")
    if facts.titles and all(
        (
            request_match is not None
            and request_match.work_id == work.id
            and title in request_match.titles
        )
        or any(
            request_title_agrees(title, expected, identified=bool(shared))
            # Item 5: the complete title plus series labels or an alternate title
            # ("We Are Legion (We Are Bob) (Bobiverse 1)"); a shared identifier
            # already names this edition, so a bare series label needs no saved series.
            or title_with_extra_part(title, {"title": expected}, identified=bool(shared))
            is not None
            for expected in (origin.title, work.title, version.title)
            if expected
        )
        for title in facts.titles
    ):
        reasons.append(TITLE_AGREES)
    else:
        conflicts.append("Embedded title is missing or differs")
    # Every catalog author credited, in any written form; extra people (an introduction,
    # an editor, an illustrator) do not make it another book.
    credits = [entry.authors for entry in (origin, work) if entry.authors]
    if facts.authors and all(
        any(authors_agree(expected, list(names), allow_extra=True) for expected in credits)
        for names in facts.authors
    ):
        reasons.append(AUTHORS_AGREE)
    elif (
        TITLE_AGREES in reasons
        and facts.authors
        and all(
            any(
                credits_request(expected, list(names), identified=bool(shared))
                for expected in credits
            )
            for names in facts.authors
        )
    ):
        # T25-1 (2026-12-19; replaces the 2026-12-09 every-requested-author rule and
        # widens T15-4): a co-written book's file credits only some catalog authors. It is
        # still the book when the title agrees and the credited author is the catalog's
        # first-listed author, or the file's edition identifier names this edition.
        reasons.append(AUTHORS_SUBSET_IDENTIFIED)
    else:
        conflicts.append("Embedded authors are missing or differ")
    language = version.language or origin.language or work.language
    if (
        facts.languages
        and language
        and any(value != language_key(language) for value in facts.languages)
    ):
        conflicts.append("Language differs")
    if facts.years and version.publication_year and facts.years != [version.publication_year]:
        conflicts.append("Recording year differs")
    if facts.abridged and (version.abridged is None or facts.abridged != [version.abridged]):
        conflicts.append("Abridgment is unknown or differs")
    if version.medium == "audio":
        credited = sorted(normalized(name) for name in version.narrators)
        if not credited or facts.narrators != [credited]:
            conflicts.append("Narrator evidence is missing or differs")
        else:
            reasons.append("Narrator agrees")
    if needs_review:
        # A pending catalog refresh is about the catalog record, not this file. When the
        # file names this edition by identifier and its title and authors agree, the file
        # is this edition and imports under its current identity (2026-12-14).
        if shared and TITLE_AGREES in reasons and AUTHORS_AGREE in reasons:
            reasons.append(PENDING_REVIEW_WAIVED)
        else:
            conflicts.append("Resolve this catalog version's pending metadata conflict")
    if origin.metadata_fields.get("identity_rejected") or work.metadata_fields.get(
        "identity_rejected"
    ):
        conflicts.append("This catalog identity was explicitly rejected")
    return MatchCandidate(
        work_id=work.id,
        version_id=version.id,
        title=work.title,
        authors=work.authors,
        version_title=version.title,
        medium=version.medium,
        narrators=version.narrators,
        language=version.language,
        year=version.publication_year,
        identifier_match=bool(shared),
        reasons=reasons,
        conflicts=conflicts,
        version_revision=version_revision(version),
        work_revision=fingerprint(
            {
                "origin": str(origin.id),
                "work": str(work.id),
                "title": work.title,
                "origin_title": origin.title,
                "authors": work.authors,
                "origin_authors": origin.authors,
                "language": work.language,
                "origin_language": origin.language,
                "rejected": bool(
                    origin.metadata_fields.get("identity_rejected")
                    or work.metadata_fields.get("identity_rejected")
                ),
            }
        ),
    )


async def match_group(db, snapshot, grouping_revision, group, *, inspection=None):
    facts = group_evidence(snapshot, group)
    request_match = None
    if inspection is not None:
        from app.importing.linked_download import inspection_match

        request_match = await inspection_match(db, inspection, group)
    conditions = []
    if facts.identifiers:
        conditions.append(
            identifier_matches_sql(
                Version.identifiers, [(item.namespace, item.value) for item in facts.identifiers]
            )
        )
    # Put every exact identifier candidate before title-only suggestions. A
    # display limit must not hide an edition or manufacture uniqueness.
    identifier_condition = or_(*conditions) if conditions else false()
    identifier_order = [identifier_condition.desc().nulls_last()] if conditions else []
    stripped = sorted(
        {variant for title in facts.titles for variant in title_search_variants(title) if variant}
    )
    if stripped:
        conditions.extend(
            [
                display_title_sql(Work.title).in_(stripped),
                display_title_sql(Version.title).in_(stripped),
            ]
        )
    needs_review = exists(
        select(ProviderObject.id).where(
            ProviderObject.version_id == Version.id,
            ProviderObject.match_status == "needs-review",
        )
    )
    rows = (
        (
            await db.execute(
                select(Version, Work, needs_review, identifier_condition)
                .join(Work)
                .where(
                    Version.medium == group.medium,
                    usable_version(),
                    or_(*conditions),
                )
                .order_by(*identifier_order, Version.id)
                .limit(MAX_CANDIDATES + 1)
                .execution_options(populate_existing=True)
            )
        ).all()
        if conditions
        else []
    )
    candidates = []
    # Many editions share the same origin. The query above refreshed those
    # origins already; resolve each redirected work once within this pass.
    # Never retain this cache across calls: a later review must see new evidence.
    canonical = {}
    for version, origin, review, _ in rows[:MAX_CANDIDATES]:
        if origin.id not in canonical:
            canonical[origin.id] = (
                await canonical_work(db, origin.id) if origin.redirect_to else origin
            )
        work = canonical[origin.id]
        candidates.append(
            candidate_evidence(facts, version, origin, work, review, request_match=request_match)
        )
    candidates.sort(
        key=lambda row: (not row.identifier_match, len(row.conflicts), str(row.version_id))
    )
    identified = [row for row in candidates if row.identifier_match]
    chosen = (
        identified[0]
        if len(identified) == 1
        and not identified[0].conflicts
        and not facts.issues
        and not (len(rows) > MAX_CANDIDATES and rows[MAX_CANDIDATES][3])
        else None
    )
    status = "matched" if chosen else "review" if candidates or facts.issues else "unmatched"
    if chosen:
        message = "One catalog edition agrees with the embedded identity evidence"
    elif len(rows) > MAX_CANDIDATES:
        message = "Too many possible versions; narrow the match manually"
    elif len(identified) > 1:
        message = "The identifier appears on multiple catalog versions; review the match"
    elif facts.issues:
        message = facts.issues[0]
    elif len(identified) == 1 and identified[0].conflicts:
        message = "; ".join(identified[0].conflicts)
    elif candidates:
        message = (
            "Possible catalog matches need review; title similarity is not an edition identifier"
        )
    else:
        message = (
            "No catalog edition of this format matches. "
            "Search for the book and add an edition from the file"
        )
    content = {
        "group_key": group.key,
        "status": status,
        "message": message,
        "evidence": facts.model_dump(),
        "candidates": [row.model_dump(mode="json") for row in candidates],
        "selected_version_id": str(chosen.version_id) if chosen else None,
        "truncated": len(rows) > MAX_CANDIDATES,
    }
    return GroupMatch(
        **content,
        revision=fingerprint(
            {
                "matcher": MATCHER_VERSION,
                "inspection": snapshot["revision"],
                "grouping": grouping_revision,
                "result": content,
            }
        ),
    )
