"""One linked download's import decision, computed without writing anything.

Shared by the test corpus (tests/corpus, with an in-memory catalog in place of the
database) and the read-only replay (fork/tools/replay_imports.py, against the live
database through a read-only role). Both run whichever BiblioHound build imports them.

It follows ``app.importing.automatic.plan_ready`` for the case the corpus covers: one
download linked to one request, one file group. Every gate is the real function, in
plan_ready's order: file inspection, content checks, catalog match (``match_group``),
the saved-book fallback (``linked_version``), whether the request still wants the book,
edition and inspection validation, then the catalog
edition lookup (``catalog_resolution.schedule``) and, when a lookup result is given,
a second pass with the resolved edition. Only writes are replaced:

- ``attach_file_edition`` keeps its gates (``edition_blocker``, request conflicts) and
  returns an unsaved edition instead of inserting one;
- the lookup's ``Operation`` insert and job enqueue become a "lookup" outcome.

Keep this in step with plan_ready: a gate added there must be added here, or the
corpus and the replay stop proving anything. Collections, continuations and
specific-edition requests are outside this path and are reported as such.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

from app.db.models import Version
from app.importing import catalog_resolution, file_editions, hold_reasons, linked_download
from app.importing.automatic import content_reason
from app.importing.collection_recordings import conflict as recording_conflict
from app.importing.extra_files import is_extra
from app.importing.match_evidence import group_evidence
from app.importing.matching import candidate_evidence, match_group


@dataclass
class Decision:
    outcome: str  # "import", "hold" or "lookup" (the build would ask a catalog provider)
    reason: str = ""
    code: str = ""
    gate: str = ""  # which step decided
    basis: str = ""  # import: "catalog-edition" or "linked-download"
    trail: list[str] = field(default_factory=list)  # every gate passed, in order
    details: list[str] = field(default_factory=list)  # what the files say, each comparison
    match: object = None  # several groups: this group's unresolved match, for the lookup
    version_id: object = None  # import: the catalog edition it would import into

    @property
    def label(self):
        return "import" if self.outcome == "import" else f"{self.outcome}:{self.code}"


def _file_problem(files):
    """plan_ready's hold text when no group is chosen and none is held."""
    return next(
        (
            file.get("reason")
            for file in files.values()
            if file["state"] != "inspected" and not is_extra(file["path"]) and file.get("reason")
        ),
        None,
    )


def _hold(reason, gate, trail):
    return Decision("hold", reason, hold_reasons.explain(reason)["code"], gate, trail=trail)


async def _unsaved_file_edition(db, admin, inspection_id, work_id, group_key, grouping_revision):
    """attach_file_edition's checks, returning an unsaved edition (never inserted)."""
    state = _CURRENT.get()
    inspection, group, work = state["inspection"], state["group"], state["work"]
    facts = group_evidence(inspection.snapshot, group)
    if blocker := file_editions.edition_blocker(facts):
        raise HTTPException(409, blocker)
    if work.metadata_fields.get("identity_rejected"):
        raise HTTPException(409, "Book identity needs review")
    request_match = await linked_download.inspection_match(db, inspection, group)
    if request_match and request_match.work_id == work.id and request_match.conflicts:
        raise HTTPException(409, request_match.conflicts[0])
    fields = file_editions.edition_fields(work, group, facts)
    version = Version(
        work_id=work.id,
        medium=group.medium,
        title=fields["title"],
        language=fields["language"],
        narrators=fields["narrators"],
        abridged=fields["abridged"],
        publication_year=fields["year"],
        identifiers=fields["identifiers"],
    )
    version.id = state["new_id"]()
    return version, True


class _Current:
    """The download being decided, for the replaced write functions (one at a time)."""

    value = None

    def get(self):
        return self.value


_CURRENT = _Current()


@contextlib.contextmanager
def no_writes(inspection, group, work, new_id):
    """Replace only the write steps; every check stays the build's own code."""
    _CURRENT.value = {"inspection": inspection, "group": group, "work": work, "new_id": new_id}
    scheduled = []

    async def enqueue(db, task, **kwargs):
        scheduled.append(task)
        return 0

    try:
        with (
            mock.patch.object(linked_download, "attach_file_edition", _unsaved_file_edition),
            mock.patch.object(catalog_resolution, "enqueue", enqueue),
        ):
            yield scheduled
    finally:
        _CURRENT.value = None


class Discard:
    """Wraps a session: added objects are dropped, so a read-only connection never writes."""

    def __init__(self, db):
        self._db = db

    def add(self, item):
        if getattr(item, "id", None) is None:
            import uuid

            item.id = uuid.uuid4()

    async def flush(self, *args, **kwargs):
        return None

    def __getattr__(self, name):
        return getattr(self._db, name)


def _quoted(values):
    return ", ".join(f'"{value}"' for value in values) or "none"


def _title_rule(value, work, catalog, verified):
    """Which title rule accepts this file title for the request, or None (each rule named)."""
    from app.domain.series_identity import (
        title_outside_series_note,
        title_outside_series_prefix,
        title_with_extra_part,
    )
    from app.domain.title_matching import request_title_agrees

    for name, accepted in (
        (
            "same title, or an omitted subtitle or edition label",
            request_title_agrees(value, work.title),
        ),
        ("series label in brackets or after ':'", title_outside_series_note(value, catalog)),
        ("series name and position before the title", title_outside_series_prefix(value, catalog)),
        (
            "subtitle, alternate title or series label after the title",
            title_with_extra_part(value, catalog),
        ),
        ("proved by the series catalog", value in verified),
    ):
        if accepted:
            return name
    return None


async def evidence_report(db, *, work, selection, inspection, group, match=None):
    """What a hold's files actually say, and each comparison with the two values it compared.

    2026-12-12: a hold must show the embedded title(s), authors, series and
    identifiers, the file names, and which check failed on which values, so a live case can
    be explained from the replay alone. Reads only.
    """
    from app.domain.person_names import authors_agree

    lines = []
    snapshot = inspection.snapshot or {}
    observed = {file["path"]: file for file in snapshot.get("files", [])}
    release = selection.frozen.get("release") or {}
    series = (await linked_download.identity(db, work, selection.owner_id))["series"]
    saved = ", ".join(
        f"{entry.get('name')} #{entry.get('position') or '?'}"
        for entry in series
        if isinstance(entry, dict)
    )
    lines.append(
        f'requested: "{work.title}" by {", ".join(work.authors or []) or "?"}; '
        f'saved series: {saved or "none"}; release: "{release.get("title") or "?"}"'
    )
    for selected in getattr(group, "files", ()):
        if selected.role != "media":
            continue
        file = observed.get(selected.path, {})
        metadata = file.get("metadata") or {}
        assertions = metadata.get("identifier_assertions") or [
            {"scheme": None, "value": value} for value in metadata.get("identifiers", [])
        ]
        ids = ", ".join(
            f"{item.get('scheme') or 'no scheme'}: {item.get('value')}"
            for item in assertions
            if not str(item.get("value", "")).lower().startswith("urn:uuid:")
        )
        lines.append(f"file: {selected.path} ({file.get('state', '?')})")
        lines.append(
            f"  embedded: title {_quoted([metadata['title']] if metadata.get('title') else [])}; "
            f"authors {_quoted(metadata.get('authors') or [])}; identifiers {ids or 'none'}; "
            f"language {', '.join(metadata.get('languages') or []) or 'none'}"
        )
    facts = group_evidence(snapshot, group)
    catalog = {"title": work.title, "authors": work.authors, "series": list(series)}
    verified = ()
    try:
        verified = (await linked_download.file_match(db, work, selection, inspection, group)).titles
    except Exception:  # noqa: BLE001 - a diagnostic must never stop the replay
        pass
    if not facts.titles:
        lines.append("title check: the files carry no title tag (the file name is used)")
    for value in facts.titles:
        rule = _title_rule(value, work, catalog, verified)
        lines.append(
            f'title check: file "{value}" vs requested "{work.title}": '
            + (f"agrees ({rule})" if rule else "DIFFERS (no title rule accepts it)")
        )
    for names in facts.authors:
        agree = bool(work.authors) and authors_agree(work.authors, list(names), allow_extra=True)
        lines.append(
            f"author check: file {_quoted(names)} vs requested {_quoted(work.authors or [])}: "
            + ("agrees" if agree else "DIFFERS")
        )
    if facts.issues:
        lines.append(f"file issues: {'; '.join(facts.issues)}")
    if match is not None:
        lines.append(
            f"edition check: {match.status}, {len(match.candidates)} catalog candidate(s)"
            + (f"; {match.message}" if match.message else "")
        )
        for candidate in match.candidates[:5]:
            lines.append(
                f'  candidate "{candidate.version_title or candidate.title}" '
                f"({'same book' if candidate.work_id == work.id else 'another book'}; "
                f"identifier {'matches' if candidate.identifier_match else 'does not match'}): "
                f"agrees: {'; '.join(candidate.reasons) or 'nothing'}; "
                f"conflicts: {'; '.join(candidate.conflicts) or 'none'}"
            )
    return lines


async def decide(
    db,
    *,
    row,
    selection,
    inspection,
    grouping_revision,
    grouping,
    work,
    approver,
    new_id,
    resolve_lookup=None,
    not_wanted=None,
    check_inspection=None,
):
    """What plan_ready would do for this single linked download (see module notes).

    ``row`` is a detached copy of the AutomaticImport row (never the session's own).
    ``resolve_lookup(facts)`` answers the provider lookup offline: it returns the
    resolved catalog edition (now in the caller's catalog, for the second pass) or None
    when no unique edition fits. Without it a scheduled lookup is reported as "lookup".

    plan_ready's two database gates, given by the replay (the corpus has no database):
    ``not_wanted`` is why the request no longer wants this book (None: it does; live
    skips the group and holds with the fallback file text), and ``check_inspection``
    is ``download_reviews.validate_inspection`` for the chosen edition.
    """
    trail = []
    # Decide the lookup afresh, as a recheck does. An earlier lookup's marker would
    # make schedule() inspect (and quiet) that old operation, which writes.
    evidence = {k: v for k, v in (row.evidence or {}).items() if k != "catalog_resolution"}
    row = SimpleNamespace(**{**vars(row), "evidence": evidence})
    files = {file["path"]: file for file in inspection.snapshot["files"]}
    if not grouping.groups:
        return _hold(_file_problem(files) or "No matching book files", "inspection", trail)
    if selection.frozen.get("collection_review") or selection.frozen["requirements"].get(
        "version_id"
    ):
        return Decision("outside", "Collection or specific-edition request")
    options = dict(
        row=row,
        selection=selection,
        inspection=inspection,
        grouping_revision=grouping_revision,
        files=files,
        work=work,
        approver=approver,
        new_id=new_id,
        resolve_lookup=resolve_lookup,
        not_wanted=not_wanted,
        check_inspection=check_inspection,
    )
    if len(grouping.groups) == 1:
        return await _group_decision(db, group=grouping.groups[0], single=True, **options)
    return await _several_groups(db, grouping=grouping, **options)


async def _several_groups(db, *, grouping, **options):
    """plan_ready for one download with several file groups (item 4, 2026-12-14).

    Each group goes through the same gates as a single group, except the two plan_ready
    keeps for single-group downloads: the saved-book fallback (``linked_version``) and the
    lookup's second pass. Then plan_ready's rules: two groups for this book hold ("Several
    file groups could satisfy this book"); one imports and the others are reported; none:
    the catalog lookup (``schedule``, with every unresolved group) or the first hold.
    """

    def named(group):
        return ", ".join(item.path for item in group.files if item.role == "media") or group.key

    decisions = []
    for group in grouping.groups:
        decision = await _group_decision(db, group=group, single=False, **options)
        decision.details = [f"group {named(group)}: {decision.label} at {decision.gate}"] + [
            "  " + line for line in decision.details
        ]
        decisions.append((group, decision))
    chosen = [(group, item) for group, item in decisions if item.outcome == "import"]
    others = [line for _, item in decisions for line in item.details]
    try:  # T15-6: copies of one book (same edition or identical files) import once
        from app.importing.automatic import same_book_copies
    except ImportError:  # a build before T15-6
        same_book_copies = None
    if len(chosen) > 1 and same_book_copies is not None:
        snapshot = options["inspection"].snapshot or {}
        files = {file["path"]: file for file in snapshot.get("files", [])}
        group_files = {
            group.key: [item.path for item in group.files if item.role == "media"]
            for group, _ in chosen
        }
        items = [
            SimpleNamespace(
                group_key=group.key,
                work_id="requested",
                version_id=item.version_id,
            )
            for group, item in chosen
        ]
        kept, copies = same_book_copies(items, group_files, files)
        if len(kept) == 1:
            group, decision = next((g, d) for g, d in chosen if g.key == kept[0].group_key)
            decision.reason = f"imports {named(group)}; " + "; ".join(
                item["reason"] for item in copies
            )
            decision.details = others
            return decision
    if len(chosen) > 1:
        text = "Several file groups could satisfy this book"
        held = _hold(text, "group-choice", ["inspection"])
        held.reason += ": " + "; ".join(named(group) for group, _ in chosen)
        held.details = others
        return held
    if chosen:
        group, decision = chosen[0]
        decision.reason = f"imports {named(group)}; the other file groups are left for review"
        decision.details = others
        return decision
    unresolved = [item.match for _, item in decisions if item.match is not None]
    db = Discard(db)
    with no_writes(
        options["inspection"], grouping.groups[0], options["work"], options["new_id"]
    ) as scheduled:
        if unresolved and await catalog_resolution.schedule(db, options["row"], unresolved):
            assert scheduled == ["metadata.resolve-import"], scheduled
            return Decision(
                "lookup",
                "The build would look up one group's edition with a catalog provider",
                "lookup",
                "catalog-lookup",
                trail=["inspection"],
                details=others,
            )
    first = decisions[0][1]
    first.details = others
    return first


async def _group_decision(
    db,
    *,
    row,
    selection,
    inspection,
    grouping_revision,
    group,
    files,
    work,
    approver,
    new_id,
    resolve_lookup,
    not_wanted,
    check_inspection,
    single,
):
    """One file group through plan_ready's gates (``single``: the download's only group)."""
    trail = ["inspection"]

    async def explained(decision, match=None):
        """A hold or lookup with what the files say (replay and corpus failure messages)."""
        try:
            decision.details = await evidence_report(
                db, work=work, selection=selection, inspection=inspection, group=group, match=match
            )
        except Exception as error:  # noqa: BLE001 - never lose the decision itself
            decision.details = [f"evidence report failed: {type(error).__name__}: {error}"]
        return decision

    db = Discard(db)
    for attempt in range(2):
        with no_writes(inspection, group, work, new_id) as scheduled:
            match = await match_group(
                db, inspection.snapshot, grouping_revision, group, inspection=inspection
            )
            reason = content_reason(group, files, selection.frozen["release"])
            reason = reason or recording_conflict([selection], group, match.evidence)
            if reason:
                return await explained(_hold(reason, "content", trail), match)
            trail.append("content")
            candidate = next(
                (c for c in match.candidates if c.version_id == match.selected_version_id), None
            )
            linked = None
            if single and match.status != "matched" and not match.truncated:
                try:
                    linked = await linked_download.linked_version(
                        db, approver, selection, inspection, group, grouping_revision, match=match
                    )
                except HTTPException as error:
                    # plan_ready does not catch this: the job fails and the import holds.
                    return await explained(
                        _hold(str(error.detail), "linked-download", trail), match
                    )
                if linked:
                    candidate = candidate_evidence(match.evidence, linked, work, work, False)
            trail.append("catalog-match" if match.status == "matched" else "linked-download")
            if (match.status != "matched" and not linked) or not candidate:
                reason = match.message
            elif candidate.work_id != work.id:
                reason = "Additional collection titles need an authorized acquisition scope"
            elif not_wanted:
                # plan_ready skips the group ("No authorized missing target remains"); with
                # nothing chosen or held it holds with the first problem file's reason.
                text = _file_problem(files) or "No matching book files"
                return Decision(
                    "hold",
                    f"Request no longer wants this book ({not_wanted}); "
                    f'the live hold shows "{text}"',
                    hold_reasons.explain(text)["code"],
                    "request-wanted",
                    trail=trail,
                )
            else:
                version = linked or await db.get(Version, candidate.version_id)
                try:
                    from app.domain.download_reviews import validate_version

                    validate_version(selection.frozen["requirements"], version, inspection, group)
                    if check_inspection is not None:
                        await check_inspection(version, group)
                except HTTPException as error:
                    return await explained(
                        _hold(str(error.detail), "edition-validation", trail), match
                    )
                trail.append("edition-validation")
                return Decision(
                    "import",
                    gate="edition-validation",
                    basis="linked-download" if linked else "catalog-edition",
                    trail=trail,
                    version_id=version.id,
                )
            if not single:
                # Several groups: the lookup is decided once for all of them.
                held = await explained(_hold(reason, "catalog-match", trail), match)
                held.match = match
                return held
            if attempt or not await catalog_resolution.schedule(db, row, [match]):
                return await explained(_hold(reason, "catalog-match", trail), match)
            trail.append("catalog-lookup")
            assert scheduled == ["metadata.resolve-import"], scheduled
            if resolve_lookup is None:
                return await explained(
                    Decision(
                        "lookup",
                        "The build would look up the edition with a catalog provider",
                        "lookup",
                        "catalog-lookup",
                        trail=trail,
                    ),
                    match,
                )
            if resolve_lookup(match.evidence) is None:
                # The provider found no unique compatible edition: the import holds.
                return await explained(_hold(reason, "catalog-lookup", trail), match)
    return _hold(reason, "catalog-match", trail)  # pragma: no cover - loop always returns
