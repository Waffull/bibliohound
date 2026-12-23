"""Use the saved book association for one complete, unambiguous download."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import select

from app.db.models import AcquisitionSelection, DownloadAttempt, Version
from app.domain.book_sources import identity
from app.domain.catalog_titles import display_title
from app.domain.person_names import credits_request
from app.domain.release_profiles import indexer_title_authors
from app.domain.series_identity import (
    title_outside_series_note,
    title_outside_series_prefix,
    title_with_extra_part,
)
from app.domain.title_matching import (
    collection_title_agrees,
    request_title_agrees,
    same_title_words,
    without_edition_qualifiers,
)
from app.domain.work_graph import canonical_work
from app.importing.file_editions import attach_file_edition
from app.importing.match_evidence import group_evidence, language_key

MULTIPLE_IDENTIFIERS = "Multiple edition identifiers require review"
UNSUPPORTED_IDENTIFIERS = "Catalog identifiers do not support all embedded assertions"
_NAME_PARTS = re.compile(r"\s+[-–—]\s+|_-_")
_NAME_LABELS = re.compile(r"\s*[\(\[][^\(\)\[\]]*[\)\]]\s*$")


def _labelled_title(value, catalog):
    """The complete requested title with a series label or allowed subtitle around it
    (items 6 and 11): "Morning Star: Book III of the Red Rising Trilogy", "Zombie Rules
    (Book 3): Zfinity". Content words, bare volume labels and positions that contradict
    the saved series still disagree."""
    return (
        title_outside_series_note(value, catalog) is not None
        or title_outside_series_prefix(value, catalog) is not None
        or title_with_extra_part(value, catalog) is not None
    )


def _title_agrees(value, work, catalog, verified_titles, **options):
    return (
        request_title_agrees(value, work.title, **options)
        or _labelled_title(value, catalog)
        or value in verified_titles
    )


def _credits_cover(work, names, identified=False):
    """The file credits the requested book (T25-1, 2026-12-19): every catalog author,
    or for a co-written book the first-listed author, or any one catalog author when an
    edition identifier of the book also matches. Extra people (an introduction, an editor)
    are fine. The title is checked separately and must agree too."""
    return bool(work.authors) and credits_request(work.authors, list(names), identified=identified)


def file_name_names_request(path, work):
    """Whether a file name such as "Time Machine, The - H. G. Wells.epub" names the book.

    Used only when the file carries no title tag: one part must be the requested title
    and another must credit every requested author, in any written form.
    """
    stem = PurePosixPath(path).stem
    while (label := _NAME_LABELS.search(stem)) and label.start() > 0:
        stem = stem[: label.start()]
    parts = [part.strip() for part in _NAME_PARTS.split(stem) if part.strip()]
    if len(parts) < 2 or not work.authors:
        return False
    return any(
        request_title_agrees(title, work.title)
        and any(
            index != position and _credits_cover(work, [credit])
            for position, credit in enumerate(parts)
        )
        for index, title in enumerate(parts)
    )


def request_file_conflicts(
    work,
    release,
    facts,
    *,
    series=(),
    reviewed_collection=False,
    verified_titles=(),
    identified=False,
):
    """Absent tags are neutral; contradictory tags need a different download or correction."""
    from app.domain.book_identity import without_placeholder_authors

    # T34: a placeholder credit ("Unknown") is an absent tag, wherever conflicts are read.
    facts = without_placeholder_authors(facts, work.authors)
    catalog = {"title": work.title, "authors": work.authors, "series": list(series)}
    title_agrees = bool(facts.titles) and all(
        _title_agrees(
            value, work, catalog, verified_titles, allow_extra_subtitle=reviewed_collection
        )
        for value in facts.titles
    )
    authors_agree_ = bool(facts.authors) and all(
        _credits_cover(work, names, identified) for names in facts.authors
    )
    conflicts = list(facts.issues)
    # Several ISBNs can describe formats of the same book. Independent title
    # and author tags can confirm a book request without selecting an edition.
    if title_agrees and authors_agree_:
        conflicts = [issue for issue in conflicts if issue != MULTIPLE_IDENTIFIERS]
    if facts.titles and not title_agrees:
        conflicts.append("The files name a different book")
    if facts.authors and not authors_agree_:
        conflicts.append("The files name a different author")
    if work.language and any(value != language_key(work.language) for value in facts.languages):
        conflicts.append("The files use a different language")
    return conflicts


def agrees_with_request(
    work, release, facts, *, series=(), verified_titles=(), paths=(), identified=False
):
    """The file proves the requested book; release names decide only for untagged files."""
    from app.domain.book_identity import without_placeholder_authors

    # T33: calibre's "Unknown" and similar placeholders are missing credits, not
    # another author; the release's own title and author then decide.
    placeholders_only = bool(facts.authors)
    facts = without_placeholder_authors(facts, work.authors)
    placeholders_only = placeholders_only and not facts.authors
    if request_file_conflicts(
        work,
        release,
        facts,
        series=series,
        verified_titles=verified_titles,
        identified=identified,
    ) or work.metadata_fields.get("identity_rejected"):
        return False
    if not display_title(work.title) or not work.authors:
        return False
    from app.domain.book_identity import file_agrees, release_names_book

    if file_agrees(work, facts, identified):
        # T31: the file's own title and credits pass the evidence-first matcher.
        return True
    if placeholders_only and facts.titles and release_names_book(work, release, facts):
        # T33: no usable file credit ("Unknown"): the file's full title and the release's
        # own title and author evidence decide.
        return True
    catalog = {"title": work.title, "authors": work.authors, "series": list(series)}
    file_titles_agree = bool(facts.titles) and all(
        _title_agrees(value, work, catalog, verified_titles) for value in facts.titles
    )
    file_authors_cover = bool(facts.authors) and all(
        _credits_cover(work, names, identified) for names in facts.authors
    )
    # Untagged ebooks: "Title - Author.epub" proves the book the same way tags would.
    named = bool(paths) and all(file_name_names_request(path, work) for path in paths)
    # A file title that leaves out the catalog subtitle ("Atmosphere" for "Atmosphere:
    # A Love Story") is shared by other books; only a full title proves the book alone.
    # verified_titles also lists short titles that agree only by leaving out the
    # subtitle; only series-identity corroboration counts as a full title here.
    full_titles = file_titles_agree and all(
        (value in verified_titles and not request_title_agrees(value, work.title))
        or _labelled_title(value, catalog)
        or same_title_words(
            without_edition_qualifiers(value), without_edition_qualifiers(work.title)
        )
        # T25-2: the requested collection under its own collection labels is its full title.
        or collection_title_agrees(value, work.title)
        for value in facts.titles
    )
    if (full_titles or (not facts.titles and named)) and (
        file_authors_cover or (not facts.authors and named)
    ):
        # The file names the requested book. The release was matched to the request
        # when it was chosen; its indexer title and credits are not checked again.
        return True
    if file_titles_agree and file_authors_cover:
        # A short file title: the release must not name a different book.
        return request_title_agrees(release.get("title", ""), work.title) or not release.get(
            "title"
        )
    if work.language and any(value != language_key(work.language) for value in facts.languages):
        return False
    credited_source = release.get("source") in {"audiobookbay", "prowlarr"}
    # Proxied releases with an exact catalog author/title pair can identify an
    # otherwise untagged download. The caller has verified the complete manifest.
    credited_release = (
        credited_source
        and release.get("source") == "prowlarr"
        and bool(
            indexer_title_authors(
                SimpleNamespace(
                    source=release["source"],
                    title=release.get("title", ""),
                    raw_title=release.get("raw_title") or release.get("title", ""),
                    authors=[],
                ),
                {**catalog, "series": []},
            )
        )
    )
    # Untagged files: the release's own names decide, in any written form.
    if not request_title_agrees(release.get("title", ""), work.title) and not credited_release:
        return False
    release_authors = [name for name in release.get("authors", []) if name]
    if release_authors and not credits_request(work.authors, release_authors):
        return False
    if not release_authors and not facts.authors and not credited_release:
        return False
    return True


@dataclass(frozen=True)
class RequestFileMatch:
    work_id: UUID
    titles: tuple[str, ...]
    conflicts: list[str]
    agrees: bool


async def edition_identified(db, work, facts):
    """Whether an ISBN or ASIN in the files belongs to one of the book's catalog editions."""
    found = {(item.namespace, item.value) for item in facts.identifiers}
    if not found:
        return False
    from app.importing.match_evidence import catalog_identifiers

    rows = await db.scalars(select(Version.identifiers).where(Version.work_id == work.id))
    return any(found & catalog_identifiers(values or {}) for values in rows)


async def file_match(db, work, selection, inspection, group):
    """One request-scoped decision for automatic import, candidates and review."""
    facts = group_evidence(inspection.snapshot, group)
    catalog = {
        "title": work.title,
        "series": (await identity(db, work, selection.owner_id))["series"],
    }
    # The same title rule as the request check below (items 5, 6, 11): a title that agrees
    # only through a series label or subtitle must count here too, or the edition check
    # (matching.candidate_evidence) calls it "Embedded title is missing or differs" and an
    # identified edition holds a file the request accepts (We Are Legion).
    titles = tuple(value for value in facts.titles if _title_agrees(value, work, catalog, ()))
    if len(titles) != len(facts.titles):
        from app.importing.series_identity import corroborated_titles

        titles = await corroborated_titles(
            db, work, selection, inspection, group, facts, catalog["series"]
        )
    options = {
        "series": catalog["series"],
        "verified_titles": titles,
        "identified": await edition_identified(db, work, facts),
    }
    paths = tuple(item.path for item in getattr(group, "files", ()) if item.role == "media")
    conflicts = request_file_conflicts(work, selection.frozen["release"], facts, **options)
    agrees = agrees_with_request(work, selection.frozen["release"], facts, **options, paths=paths)
    if contradiction := await file_series_contradiction(db, work, inspection.snapshot, group):
        conflicts, agrees = [*conflicts, contradiction], False
    return RequestFileMatch(work.id, titles, conflicts, agrees)


def file_series(snapshot, group) -> list[list]:
    """T39: the series tags in the book's own files (EPUB
    calibre:series / series_index or belongs-to-collection; audio series / series-part)."""
    observed = {file["path"]: file for file in snapshot.get("files") or []}
    out = []
    for selected in getattr(group, "files", ()):
        if selected.role != "media" or selected.path not in observed:
            continue
        file = observed[selected.path]
        tagged = (file.get("metadata") or {}).get("series")
        if not tagged:
            tags = (file.get("technical") or {}).get("tags") or {}
            if tags.get("series"):
                tagged = [tags["series"], tags.get("series-part")]
        if tagged and tagged[0] and tagged not in out:
            out.append([str(tagged[0]), str(tagged[1]) if tagged[1] else None])
    return out


async def file_series_contradiction(db, work, snapshot, group) -> str | None:
    """The plain reason when a file's series tag gives another position in a series whose
    position for this book a source knows; an unknown position never blocks (logged)."""
    import logging

    from app.domain import book_match as bm
    from app.domain.book_identity import match_context

    tagged = file_series(snapshot, group)
    if not tagged:
        return None

    def key(name):
        return " ".join(t for t in bm.tokens(name) if t not in bm.ARTICLES)

    context = await match_context(db, work.id)
    known = {key(n): bm._num(str(p)) for n, p in context.get("series") or [] if p}
    for name, position in tagged:
        want = known.get(key(name))
        if position and want and bm._num(position) != want:
            return (f"The file's series tag says book {bm._num(position)} of {name}; this book is "
                    f"book {want}")  # fmt: skip
        if position and not want:
            logging.getLogger(__name__).info(
                "File series tag %s #%s for %r: no source knows this book's position; accepted",
                name, position, work.title,
            )  # fmt: skip
    return None


async def inspection_match(db, inspection, group):
    row = (
        await db.execute(
            select(AcquisitionSelection, DownloadAttempt)
            .join(DownloadAttempt, DownloadAttempt.selection_id == AcquisitionSelection.id)
            .where(DownloadAttempt.inspection_id == inspection.id)
        )
    ).one_or_none()
    if not row:
        return None
    selection, attempt = row
    if selection.frozen.get("collection_review"):
        return None
    from app.domain import download_memberships

    if len(await download_memberships.for_attempt(db, attempt.id)) != 1:
        return None
    work = await canonical_work(db, UUID(selection.frozen["origin_work_id"]))
    return await file_match(db, work, selection, inspection, group)


async def linked_version(db, approver, selection, inspection, group, grouping_revision, *, match):
    # Specific-edition requests must retain their stronger edition evidence.
    rule = selection.frozen["requirements"]
    if rule.get("version_id") or rule["medium"] != group.medium:
        return None
    work = await canonical_work(db, UUID(selection.frozen["origin_work_id"]))
    facts = group_evidence(inspection.snapshot, group)
    decision = await file_match(db, work, selection, inspection, group)
    if not decision.agrees:
        return None
    identified = [candidate for candidate in match.candidates if candidate.identifier_match]
    if identified:
        if MULTIPLE_IDENTIFIERS in facts.issues:
            # Preserve the assertions in the file-edition evidence, but do not
            # arbitrarily pick one ISBN's edition. Known identity or recording
            # conflicts still block the saved-book fallback.
            if any(
                candidate.work_id != work.id or set(candidate.conflicts) - {UNSUPPORTED_IDENTIFIERS}
                for candidate in identified
            ):
                return None
            version, _ = await attach_file_edition(
                db, approver, inspection.id, work.id, group.key, grouping_revision
            )
            return version
        # Missing tags do not undo the saved book selection. Keep the edition
        # when its identifier uniquely belongs to that book, but never erase
        # contradictory tags, another work, or an ambiguous identifier.
        missing = set()
        if not facts.titles:
            missing.add("Embedded title is missing or differs")
        if not facts.authors:
            missing.add("Embedded authors are missing or differ")
        if (
            len(identified) != 1
            or identified[0].work_id != work.id
            or set(identified[0].conflicts) - missing
        ):
            return None
        return await db.get(Version, identified[0].version_id)
    version, _ = await attach_file_edition(
        db, approver, inspection.id, work.id, group.key, grouping_revision
    )
    return version


async def linked_collection_version(
    db, approver, members, inspection, group, grouping_revision, match
):
    """Per-book file evidence must corroborate a reviewed collection mapping."""
    from pathlib import PurePosixPath

    group_paths = {f.path for f in group.files}
    eligible = []
    for member in members:
        review = member.frozen.get("collection_review")
        if not review:
            continue
        root = member.frozen["descriptor"]["name"]
        paths = {
            str(PurePosixPath(p).relative_to(root)) if p.startswith(root + "/") else p
            for p in review["paths"]
        }
        if paths == group_paths:
            eligible.append(member)
    if len(eligible) != 1:
        return None
    member = eligible[0]
    if (
        member.frozen["requirements"].get("version_id")
        or member.frozen["requirements"]["medium"] != group.medium
    ):
        return None
    work = await canonical_work(db, UUID(member.frozen["origin_work_id"]))
    facts = group_evidence(inspection.snapshot, group)
    # A filename or uploader claim cannot supply missing embedded identity here.
    if (
        not facts.titles
        or not facts.authors
        or work.metadata_fields.get("identity_rejected")
        or request_file_conflicts(work, member.frozen["release"], facts, reviewed_collection=True)
    ):
        return None
    identified = [c for c in match.candidates if c.identifier_match]
    if identified:
        if len(identified) != 1 or identified[0].work_id != work.id or identified[0].conflicts:
            return None
        return await db.get(Version, identified[0].version_id)
    version, _ = await attach_file_edition(
        db, approver, inspection.id, work.id, group.key, grouping_revision
    )
    return version
