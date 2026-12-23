"""Read-only replay: what would this build do with BiblioHound's existing automatic imports?

Testing rule B (2026-12-11). Run it where the live install runs, before each deploy,
as a one-off container from the *candidate* image, never inside the live container.
It changes nothing:

- it connects as the dedicated read-only role (REPLAY_DB_USER / REPLAY_DB_PASSWORD)
  with ``default_transaction_read_only=on`` and rolls back at the end;
- download folders are mounted read-only; files are re-inspected by this build's own
  inspector where they are still present, otherwise the stored inspection is used;
- database writes in the decision path are replaced (see decision_path.py), the job
  queue is never touched, and no catalog provider is called: where the build would ask
  a provider for the edition, the replay reports "lookup".

For each automatic import it prints the current state and what this build would do:
``import``, ``hold:<code>`` (with the reason), ``lookup``, or ``outside`` (a collection
or other case the single-download path does not decide). A build ships only when every
remaining hold is explained.

Environment: REPLAY_DB_USER, REPLAY_DB_PASSWORD, REPLAY_DB_HOST (default postgres),
REPLAY_DB_PORT (5432), REPLAY_DB_NAME (dewarr).

Usage: python /app/fork/tools/replay_imports.py [--all] [--days N] [--stored-inspection]
  default: imports that are held or still inspecting
  --all:   also imports that completed, so a build that would now hold them shows up
  --stored-inspection: decide from the stored inspection, as the live Recheck does;
           without it the files are re-inspected by this build (what a new download gets)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _database_url():
    user = os.environ.get("REPLAY_DB_USER")
    password = os.environ.get("REPLAY_DB_PASSWORD")
    if not user or not password:
        sys.exit("Set REPLAY_DB_USER and REPLAY_DB_PASSWORD (the read-only replay role)")
    host = os.environ.get("REPLAY_DB_HOST", "postgres")
    port = os.environ.get("REPLAY_DB_PORT", "5432")
    name = os.environ.get("REPLAY_DB_NAME", "dewarr")
    return f"postgresql+psycopg://{quote(user)}:{quote(password)}@{host}:{port}/{quote(name)}"


# T42: BiblioHound's secret-key file, not its /config folder, is what the
# replay must not see; /config/import-journals may be mounted read-only.
KEY_FILES: list[str | None] = []


def key_files() -> list[str]:
    config = os.environ.get("CONFIG_DIR", "/config")
    return sorted({path for path in [*KEY_FILES, f"{config}/app_key"] if path})


def _configure():
    """Point the app's settings at the replay role only, before any app import.

    Nothing here decrypts a secret, so a fresh throwaway key is enough.
    """
    os.environ["BOOK_DATABASE_URL"] = _database_url()
    KEY_FILES.append(os.environ.pop("BOOK_SECRET_KEY_FILE", None))
    from cryptography.fernet import Fernet

    os.environ["BOOK_SECRET_KEY"] = Fernet.generate_key().decode()
    os.environ["BOOK_ENV_FILE"] = ""


def _detached(row):
    """A plain copy of a database row, so nothing the decision touches can be flushed."""
    return SimpleNamespace(
        **{column.key: getattr(row, column.key) for column in row.__table__.columns}
    )


def _reinspect(inspection):
    """This build's inspector on the files as they are now (read-only), if present."""
    from app.importing.inspection import InspectionError, inspect_download

    snapshot = inspection.snapshot or {}
    root, relative = snapshot.get("source_path"), snapshot.get("relative_path")
    try:  # item 3: gone, not mounted, or unreadable are told apart (a build before: absent)
        from app.importing import missing_files
    except ImportError:
        missing_files = None
    if missing_files is not None and missing_files.source_state(snapshot) != "present":
        return None, f"stored inspection ({missing_files.describe(snapshot)})"
    if not root or not relative or not (Path(root) / relative).exists():
        return None, "stored inspection (files no longer in the download folder)"
    try:
        fresh = inspect_download(
            Path(root), relative, selected_paths=snapshot.get("selected_paths")
        )
    except (InspectionError, OSError) as error:
        return None, f"stored inspection (re-inspection failed: {error})"
    return fresh, "re-inspected"


def opf_facts(path):
    """Everything an EPUB's package file says about the book, read directly (read-only).

    The inspector keeps the first title only; this shows every dc:title (with EPUB 3
    title-type), creator (role, file-as), identifier (scheme), Calibre and EPUB 3 series
    metadata, publisher and language, so a hold can be explained from the replay alone.
    """
    import zipfile
    from xml.etree import ElementTree

    try:
        with zipfile.ZipFile(path) as book:
            container = ElementTree.fromstring(book.read("META-INF/container.xml"))
            rootfile = container.find(".//{*}rootfile").attrib["full-path"]
            package = ElementTree.fromstring(book.read(rootfile))
    except (OSError, KeyError, AttributeError, zipfile.BadZipFile, ElementTree.ParseError) as error:
        return [f"opf: cannot read the package file ({type(error).__name__}: {error})"]
    metadata = package.find("{*}metadata")
    if metadata is None:
        return ["opf: no metadata element"]
    refines = {}
    for meta in metadata.findall("{*}meta"):
        if meta.attrib.get("refines") and meta.text:
            refines.setdefault(meta.attrib["refines"].lstrip("#"), []).append(
                f"{meta.attrib.get('property')}={meta.text.strip()}"
            )

    def described(node):
        extra = [f"{key.split('}')[-1]}={value}" for key, value in node.attrib.items()]
        extra += refines.get(node.attrib.get("id", ""), [])
        text = " ".join((node.text or "").split())[:200]
        return f'"{text}"' + (f" [{', '.join(extra)}]" if extra else "")

    lines = []
    for name in ("title", "creator", "contributor", "identifier", "publisher", "language"):
        nodes = metadata.findall(f"{{*}}{name}")
        if nodes:
            lines.append(f"opf {name}: " + "; ".join(described(node) for node in nodes[:10]))
    series = [
        f"{meta.attrib.get('name') or meta.attrib.get('property')}="
        f"{meta.attrib.get('content') or (meta.text or '').strip()}"
        for meta in metadata.findall("{*}meta")
        if (meta.attrib.get("name") or meta.attrib.get("property") or "")
        in {"calibre:series", "calibre:series_index", "belongs-to-collection", "group-position"}
    ]
    lines.append(f"opf series: {', '.join(series) or 'none'}")
    return lines


def file_facts(inspection, group):
    """opf_facts for each EPUB of the group that is still in the download folder.

    T16-2 (2026-12-17; live: Honoured Enemy): a single-file download is the source
    itself; the file's state uses the same rule as the files-gone check, so this line can
    no longer say "gone" for a file the build finds present.
    """
    from app.importing import missing_files

    snapshot = inspection.snapshot or {}
    lines = []
    for selected in getattr(group, "files", ()):
        if selected.role != "media" or not selected.path.lower().endswith(".epub"):
            continue
        state = missing_files.file_state(snapshot, selected.path)
        path = missing_files.file_path(snapshot, selected.path)
        if state == missing_files.MISSING:
            lines.append(f"opf: {selected.path} is no longer in the download folder")
            continue
        if state != missing_files.PRESENT or path is None or not path.is_file():
            lines.append(f"opf: {selected.path} cannot be read here (permission or mount)")
            continue
        lines.append(f"opf file: {path}")
        lines += ["  " + line for line in opf_facts(path)]
    return lines


async def _import_step(db, row):
    """An import that already started: what the per-build recheck does with its entries.

    T15-1 (2026-12-16): "outside" is not a result. Builds with the import-step
    preview say, per held entry, whether it is queued again and which publication check
    (if any) would stop it; older builds never retried these on their own.
    """
    import decision_path

    try:
        from app.importing import import_step
    except ImportError:
        reason = "Import already started; held at the import step (this build never retries it)"
        return decision_path.Decision("hold", reason, code="import-step-held", gate="import step")
    found = await import_step.preview(db, row)
    if found.outcome == "publish":
        decision = decision_path.Decision(
            "import",
            f"Import step retried by this build: {found.reason}",
            gate="import step",
            basis="import-step",
        )
    elif found.outcome == "hold":
        decision = decision_path.Decision(
            "hold",
            f"Import step retried by this build, still held: {found.reason}",
            code="import-step-held",
            gate="import step",
        )
    elif found.outcome == "close":
        decision = decision_path.Decision(
            "close", f"Closed by this build: {found.reason}", gate="import step"
        )
    else:
        decision = decision_path.Decision("waiting", found.reason, gate="import step")
    decision.details = found.entries
    return decision


async def _not_wanted(db, selection):
    """plan_ready's "wanted" check: None, or why the request no longer wants the book."""
    from fastapi import HTTPException

    from app.domain import download_reviews
    from app.domain.acquisition import RequestSpec, assess

    try:
        owner, intent, _ = await download_reviews.requester_authority(db, selection)
    except HTTPException as error:
        return f"requester: {error.detail}"
    outcomes = await assess(
        db, owner, intent.work_id, RequestSpec.model_validate(intent.specification)
    )
    states = [item["state"] for item in outcomes if item["slot"] == selection.frozen["slot"]]
    return None if "wanted" in states else f"request state: {', '.join(states) or 'none'}"


async def kept_copies(db):
    """T16-1: library copies the scan holds for review although BiblioHound imported them.

    Per copy: the asset, its confirmed import, the published paths this build finds in the
    copy's last observed files (it keeps the match on the next scan) and those it does not
    find (the copy stays for review). Empty on builds without the rule.
    """
    try:
        from app.importing import imported_copies
    except ImportError:
        return []
    from sqlalchemy import select

    from app.db.models import LibraryAsset, ProviderObject

    copies = []
    for asset in await db.scalars(
        select(LibraryAsset)
        .where(LibraryAsset.match_status == "needs-review", LibraryAsset.version_id.is_not(None))
        .order_by(LibraryAsset.id)
    ):
        entry = await imported_copies.confirmed_import(db, asset.id, asset.version_id)
        if entry is None:
            continue
        locked = await db.scalar(
            select(ProviderObject.id).where(
                ProviderObject.kind == f"item:{asset.medium}",
                ProviderObject.external_id == asset.external_id,
                ProviderObject.version_id == asset.version_id,
                ProviderObject.manual_lock.is_(True),
            )
        )
        paths = imported_copies.published_paths(entry)
        observed = {str(file.get("path")) for file in asset.files or []}
        keeps = bool(locked) and imported_copies.kept(paths, observed)
        copies.append(
            SimpleNamespace(asset=asset, entry=entry, keeps=bool(keeps), missing=paths - observed)
        )
    return copies


async def _satisfying_copy(db, owner, intent, slot, copies):
    """The kept copy that satisfies this request once the scan keeps it, or None."""
    from sqlalchemy import select

    from app.db.models import LibraryGrant, Version
    from app.domain.acquisition import RequestSpec
    from app.domain.same_book import same_book_ids
    from app.domain.work_graph import family_ids

    media = RequestSpec.model_validate(intent.specification).media(slot)
    family = set(await db.scalars(family_ids(intent.work_id))) | set(
        await same_book_ids(db, intent.work_id)
    )
    for copy in copies:
        asset = copy.asset
        if not copy.keeps or asset.state != "present" or asset.medium not in media:
            continue
        version = await db.get(Version, asset.version_id)
        if version is None or version.work_id not in family:
            continue
        if owner.role != "admin" and not await db.scalar(
            select(LibraryGrant.library_id).where(
                LibraryGrant.user_id == owner.id, LibraryGrant.library_id == asset.library_id
            )
        ):
            continue
        return copy
    return None


async def _after_next_scan(db, row):
    """Why this hold closes once the next library scan keeps this build's copies."""
    from app.domain import download_memberships, download_reviews

    copies = [copy for copy in await kept_copies(db) if copy.keeps]
    members = await download_memberships.for_attempt(db, row.attempt_id)
    found = []
    for member in members:
        try:
            owner, intent, _ = await download_reviews.requester_authority(db, member)
        except Exception:
            return None
        copy = await _satisfying_copy(db, owner, intent, member.frozen["slot"], copies)
        if copy is None:
            return None
        found.append(copy)
    if not found:
        return None
    return (
        "the requested book is in the library as copy "
        f"{str(found[0].asset.id)[:8]} (imported by {str(found[0].entry.id)[:8]})"
    )


async def taken_folder_section(db):
    """T17-1: every held entry whose library folder is taken, with or without an automatic
    import, and what the destination check does with it."""
    try:
        from app.importing import entry_holds, import_step
    except ImportError:
        return []
    if not hasattr(entry_holds, "DESTINATION_TAKEN"):
        return []
    from sqlalchemy import select

    from app.db.models import AutomaticImport, ImportEntry

    lines = []
    for entry in await db.scalars(
        select(ImportEntry)
        .where(
            ImportEntry.state == "held",
            ImportEntry.message.in_(entry_holds.DESTINATION_TAKEN),
        )
        .order_by(ImportEntry.created_at)
    ):
        row = await db.scalar(
            select(AutomaticImport).where(AutomaticImport.import_run_id == entry.run_id)
        )
        outcome, why = await import_step.destination_preview(db, entry, row)
        owner = f"automatic import {str(row.attempt_id)[:8]}" if row else "no automatic import"
        lines.append(f"entry {str(entry.id)[:8]} ({owner}): {outcome}: {why}")
    return lines


async def copies_section(db):
    """The T16-1 copies, and the requests each satisfies after the next scan."""
    from sqlalchemy import select

    from app.db.models import AcquisitionIntent, AcquisitionTarget, User

    copies = await kept_copies(db)
    wanted = list(
        await db.execute(
            select(AcquisitionIntent, AcquisitionTarget)
            .join(AcquisitionTarget, AcquisitionTarget.intent_id == AcquisitionIntent.id)
            .where(AcquisitionTarget.state.in_(["wanted", "paused"]))
            .order_by(AcquisitionIntent.created_at)
        )
    )
    lines = []
    for copy in copies:
        asset = copy.asset
        line = (
            f"copy {str(asset.id)[:8]} ({asset.state}) imported by entry {str(copy.entry.id)[:8]}"
        )
        if copy.keeps and asset.state != "present":
            line += ": not counted (the library reports it missing)"
        elif copy.keeps:
            line += ": keeps its match on the next library scan"
        else:
            shown = ", ".join(sorted(copy.missing)) or "no manual match recorded"
            line += f": stays for review (not found in the library: {shown})"
        lines.append(line)
        for intent, target in wanted:
            owner = await db.get(User, intent.owner_id)
            if (
                copy.keeps
                and asset.state == "present"
                and await _satisfying_copy(db, owner, intent, target.slot, [copy])
            ):
                lines.append(f"    request {str(intent.id)[:8]} ({target.slot}) is satisfied")
    return lines


async def replay_one(db, row, *, reinspect=True):
    import decision_path

    from app.db.models import (
        AcquisitionSelection,
        AutomaticImportPolicy,
        DownloadAttempt,
        DownloadInspection,
        User,
    )
    from app.domain import download_memberships, download_reviews
    from app.domain.work_graph import canonical_work
    from app.importing.grouping import current_grouping, proposed

    attempt = await db.get(DownloadAttempt, row.attempt_id)
    selection = await db.get(AcquisitionSelection, attempt.selection_id)
    inspection = await db.get(DownloadInspection, row.inspection_id) if row.inspection_id else None
    # Builds that follow a reassigned review (item 5) recheck the review's current files.
    from app.importing import automatic

    follow = getattr(automatic, "reassigned_review", None)
    if follow is not None and (followed := await follow(db, row)):
        inspection = followed
    work = await canonical_work(db, UUID(selection.frozen["origin_work_id"]))
    title = f'"{work.title}" by {", ".join(work.authors or []) or "?"}'
    hold = (row.evidence or {}).get("hold")
    before = row.state + (f":{hold.get('code')}" if hold else "")
    if inspection is None or not inspection.snapshot:
        return title, before, decision_path.Decision("outside", "Not inspected yet"), "-"
    # Builds with the dead-hold closer (2026-12-11) close these quietly.
    closer = getattr(automatic, "dead_hold_reason", None)
    if closer is not None and (found := await closer(db, row)):
        reason = f"Closed by this build: {found[1]}"
        return title, before, decision_path.Decision("close", reason), "-"
    # T16-1: the same closer once the library scan keeps the copies this build keeps.
    if row.state == "held" and (after := await _after_next_scan(db, row)):
        reason = f"Closed by this build after the next library scan: {after}"
        return title, before, decision_path.Decision("close", reason), "-"
    # The live recheck (automatic.retry_held / retry_held_once) never re-decides these;
    # a decision here would only show what a fresh download would do.
    evidence = row.evidence or {}
    if row.import_run_id:
        return title, before, await _import_step(db, row), "import step"
    if evidence.get("release_rejection"):
        reason = "Release rejected; the request searches for a replacement instead"
        return title, before, decision_path.Decision("outside", reason), "-"
    if await download_reviews.has_imports(db, inspection.id):
        reason = "These files were already imported through another path; dead hold"
        return title, before, decision_path.Decision("outside", reason), "-"
    if len(await download_memberships.for_attempt(db, attempt.id)) != 1:
        outside = decision_path.Decision("outside", "Download serves several requests")
        return title, before, outside, "-"
    if reinspect:
        fresh, source = _reinspect(inspection)
    else:
        fresh, source = None, "stored inspection (--stored-inspection)"
    copy = SimpleNamespace(id=inspection.id, state=inspection.state, snapshot=inspection.snapshot)
    if fresh is not None:
        copy.snapshot = fresh
        grouping_revision, grouping = "replay", proposed(fresh)
    else:
        grouping_revision, grouping = await current_grouping(db, inspection)
    not_wanted = await _not_wanted(db, selection)

    async def check_inspection(version, group):
        await download_reviews.validate_inspection(db, inspection.id, version=version, group=group)

    policy = await db.get(AutomaticImportPolicy, row.policy_id) if row.policy_id else None
    approver = await db.get(User, policy.approved_by) if policy else None
    decision = await decision_path.decide(
        db,
        row=_detached(row),
        selection=selection,
        inspection=copy,
        grouping_revision=grouping_revision,
        grouping=grouping,
        work=work,
        approver=approver,
        new_id=uuid4,
        not_wanted=not_wanted,
        check_inspection=check_inspection,
    )
    if decision.outcome in {"hold", "lookup"} and len(grouping.groups) == 1:
        decision.details = decision.details + file_facts(copy, grouping.groups[0])
    try:
        from app.importing import missing_files
    except ImportError:  # a build before item 3
        missing_files = None
    if (
        decision.outcome in {"import", "hold", "lookup"}
        and missing_files is not None
        and missing_files.source_state(inspection.snapshot) == missing_files.MISSING
    ):
        # Item 3, widened by T15-5: whatever the files would give, they are gone; the
        # request is searched for again.
        decision = decision_path.Decision(
            "re-download",
            f"The files are gone from the download folder (with them: {decision.outcome}"
            + (f", {decision.reason[:120]}" if decision.reason else "")
            + "): the download is closed and the request searched for again (no blocklist)",
            gate=decision.gate,
            trail=decision.trail,
            details=decision.details,
        )
    return title, before, decision, source


async def wanted_section(db):
    """Fork item 4: what the wanted re-search would do, and the F-1 duplicate list."""
    from app.db.models import AcquisitionIntent

    try:
        from app.domain import wanted_research
    except ImportError:  # an image before item 4
        return None
    try:  # item 7: every open request still waiting for a download
        from app.domain.request_overview import waiting_requests
    except ImportError:  # an image before item 7
        waiting_requests = None
    try:
        async with db.begin_nested():
            section = {
                "preview": await wanted_research.preview(db),
                "duplicates": await wanted_research.duplicate_requests(db),
                "twins": await wanted_research.waiting_duplicates(db)
                if hasattr(wanted_research, "waiting_duplicates")
                else None,
                **({"waiting": await waiting_requests(db)} if waiting_requests else {}),
            }
    except Exception as error:  # an error line, never a half-printed report
        return {"error": f"{type(error).__name__}: {error}"}
    try:  # T23-1: the title and author check's evidence for each waiting request
        from app.domain.admin_pick import rejected_evidence
    except ImportError:  # an image before test.24
        return section
    evidence = []
    for row in section.get("waiting") or []:
        try:
            async with db.begin_nested():
                intent = await db.get(AcquisitionIntent, UUID(row["request"]))
                found = await rejected_evidence(db, intent) if intent else []
        except Exception as error:
            found = [{"error": f"{type(error).__name__}: {error}"}]
        if found:
            evidence.append({"request": row["request"], "book": row["book"], "targets": found})
    section["evidence"] = evidence
    return section


def report_evidence(evidence):
    """T23-1: up to 10 releases per waiting request the title and author check rejected."""
    print(f"\nRejected as not clearly this book, per waiting request (T23-1): {len(evidence)}")
    for entry in evidence:
        for target in entry["targets"]:
            if "error" in target:
                print(f"    {entry['request'][:8]}  {entry['book']!r}: error {target['error']}")
                continue
            print(
                f"    {entry['request'][:8]}  {entry['book']!r} ({target['slot']}), search "
                f"{target['searched']}: {target['rejected_by_identity']} of {target['found']} "
                "found releases rejected by the title and author check (closest first)"
            )
            print(
                f"        catalog: title {target['catalog_title']!r}; authors "
                f"{target['catalog_authors']}; series {target['catalog_series'] or 'none'}"
            )
            for item in target["items"]:
                print(f"        - [{item['source']}] {item['release_name']!r}")
                authors = item["release_authors"]
                print(
                    f"            compared title {item['release_title']!r}; release authors "
                    f"{authors if authors is not None else 'not stored'}"
                )
                checks = item["checks"]
                if checks is None:
                    # T38: BiblioHound deletes a search's source results 25 minutes after it ran,
                    # at the next search; only the stored name and credits remain, so only
                    # the title and author can be re-checked (the line below).
                    print(
                        "            checks: the source result was deleted (results are kept "
                        "25 minutes); title and author re-checked from the stored name only"
                    )
                elif "error" in checks:
                    print(f"            checks: error {checks['error']}")
                else:
                    print(
                        "            checks: title agrees "
                        f"{checks['title_agrees']}; series label agrees "
                        f"{checks['series_label_agrees']}; author shared "
                        f"{checks['shares_author']}; author in release name "
                        f"{checks['author_in_name'] or 'no'}; same ISBN {checks['same_edition']}"
                        + (
                            f"; part {checks['part'][0]} of {checks['part'][1]}"
                            if checks["part"]
                            else ""
                        )
                    )
                reading = item.get("reading")
                if reading:
                    # T24: the matched author text, and the part that did not fit.
                    title = (
                        f"catalog title found as {reading['title_text']!r}"
                        if reading["title_text"]
                        else "catalog title not in the name; the name's title part reads "
                        f"{reading.get('name_title') or '(nothing)'!r}"
                    )
                    labels = reading.get("labels") or []
                    print(
                        f"            name reads: author {reading['author_text'] or 'not found'}; "
                        f"{title}"
                        + (f"; labels {labels}" if labels else "")
                        + (f"; verdict: {reading['why']}" if reading["why"] else "")
                        + (
                            f"; not downloaded: {reading['unconfirmed']}"
                            if reading.get("unconfirmed")
                            else ""
                        )
                    )
                    if reading.get("tokens"):
                        print(f"            tokens: {reading['tokens']}")
                # T25-4: an explicit verdict for this build.
                verdict = item.get("this_build") or "unknown (older image)"
                print(f"            this build: {verdict}")
                others = [r for r in item["reasons"] if "corroborate the catalog" not in r]
                if others:
                    print(f"            other reasons: {'; '.join(others)}")


def report_wanted(section):
    """Print the wanted section; False when it failed."""
    if section is None:
        return True
    print("\nWanted re-search (fork item 4), read-only preview:")
    if "error" in section:
        print(f"    error: {section['error'][:400]}")
        print("REPLAY FAILED: the wanted re-search preview raised an error; do not deploy")
        return False
    view = section["preview"]
    state = f"every {view['hours']:g} h, {view['batch']} per hourly run"
    print(f"    setting: {'on, ' + state if view['enabled'] else 'off'}")
    print(f"    waiting approved requests: {view['waiting']}")
    for name, count in view["elsewhere"].items():
        print(f"    searched elsewhere ({name}): {count}")
    print(f"    due now: {len(view['due'])} (the first {view['batch']} run in the next hour)")
    for row in view["due"]:
        print(
            f"      {row['request']}  {row['book']!r} ({row['owner']})  last searched "
            f"{row['last_searched'] or 'never'}  ->  {row['action']}"
        )
    paused = (section.get("preview") or {}).get("paused")
    if paused is not None:
        print(f"\nRequests paused by a held replacement search (Darkwar rule): {len(paused)}")
        for row in paused:
            print(
                f"    {row['request'][:8]}  {row['book']!r} ({row['owner']})  recovery "
                f"{row['recovery'][:8]}; last gave up or reopened {row['last'] or 'unknown'}"
            )
            print(f"        held: {row['held'][:200]}")
            print(f"        this build: {row['action'][:300]}")
    duplicates = section["duplicates"]
    print(f"\nDuplicate requests (OPEN-ITEMS F-1): {len(duplicates)} book(s)")
    for group in duplicates:
        print(f"    {group['book']!r} ({group['owner']})")
        for entry in group["requests"]:
            print(
                f"      {entry['request']}  created {entry['created'][:16]}  "
                f"{' '.join(entry['targets'])}  ->  {entry['proposal']}"
            )
    twins = section.get("twins")
    if twins is not None:
        print("\nBooks with several approved, waiting requests, under any record (T44): "
              f"{len(twins)}")  # fmt: skip
        for group in twins:
            records = f" ({group['records']} records)" if group.get("records", 1) > 1 else ""
            print(f"    {group['book']!r}{records}: {', '.join(group['requests'])}; "
                  f"searched {group['searched']}; flagged on each card")  # fmt: skip
    if "waiting" in section:
        waiting = section["waiting"]
        print(f"\nRequests waiting for a download (item 7): {len(waiting)}")
        counts = {}
        for row in waiting:
            key = row["action"].split(":")[0].split(";")[0]
            counts[key] = counts.get(key, 0) + 1
            before = (
                f"; downloaded {row['downloads_before']}x before"
                if row["downloads_before"]
                else "; never downloaded"
            )
            print(
                f"    {row['request']}  {row['book']!r} ({row['owner']})  {row['approval']}  "
                f"{' '.join(row['targets'])}{before}; last searched "
                f"{row['last_searched'] or 'never'}"
            )
            # T23: full text, as the app shows it.
            print(f"        members see (this build): {row['shown']}")
            if row["message"] and row["message"] != row["shown"]:
                print(f"        stored text (older build): {row['message'][:160]}")
            print(f"        this build: {row['action']}")
        for key, count in sorted(counts.items()):
            print(f"    summary: {key}: {count}")
        view = section.get("preview") or section.get("research") or {}
        if isinstance(view, dict) and "due" in view:
            # T15-7: one rule for both lists; a difference is a replay error to report.
            listed = {row["request"] for row in waiting if "(due now)" in row["action"]}
            previewed = {row["request"] for row in view["due"] if row["action"] == "search"}
            agree = listed == previewed
            print(f"    due now agrees with the re-search preview: {'yes' if agree else 'NO'}")
            for request in sorted(listed ^ previewed):
                print(f"        differs: {request}")
            # T21-2: requests the Darkwar rule reopens are counted apart from "due now".
            reopened = {r["request"] for r in waiting if "(Darkwar rule)" in r["action"]}
            rule = {r["request"]: r["action"] for r in view.get("paused") or []}
            now_list = {r["request"] for r in waiting if "next hourly run (Darkwar" in r["action"]}
            now_rule = {key for key, action in rule.items() if action == "reopen"}
            same = now_list == now_rule and reopened <= set(rule)
            print(
                f"    Darkwar reopens in the next hourly run: {len(now_rule)}; "
                f"agrees with the Darkwar section: {'yes' if same else 'NO'}"
            )
            for request in sorted((now_list ^ now_rule) | (reopened - set(rule))):
                print(f"        differs: {request}")
    return True


async def _routes_here(db, destination_id):
    """T19-1: what can send a download to this library folder (saved defaults, profiles,
    active list/series policies, open selections, prepared or committed selections)."""
    from sqlalchemy import String, cast, func, select

    from app.db.models import (
        AcquisitionDefaults,
        AcquisitionProfile,
        AcquisitionSelection,
        ListAcquisitionPolicy,
        Operation,
    )

    key = str(destination_id)
    counts = {
        "saved defaults": await db.scalar(
            select(func.count()).where(cast(AcquisitionDefaults.preferences, String).contains(key))
        ),
        "profiles": await db.scalar(
            select(func.count()).where(cast(AcquisitionProfile.preferences, String).contains(key))
        ),
        "active list/follow policies": await db.scalar(
            select(func.count()).where(
                ListAcquisitionPolicy.active.is_(True),
                cast(ListAcquisitionPolicy.configuration, String).contains(key),
            )
        ),
        "open or held selections": await db.scalar(
            select(func.count()).where(
                Operation.kind.in_(["acquisition.auto-select", "series.requests"]),
                Operation.status.in_(["queued", "running", "held"]),
                cast(Operation.payload, String).contains(key),
            )
        ),
        "prepared or downloading": await db.scalar(
            select(func.count()).where(
                AcquisitionSelection.destination_id == destination_id,
                AcquisitionSelection.state.in_(["prepared", "committed"]),
            )
        ),
    }
    used = [f"{count} {name}" for name, count in counts.items() if count]
    return "routes here: " + ", ".join(used) if used else "nothing routes here"


async def routes_section(db, days=60):
    """Item 10: per release type, the client this build uses and each folder's failed check.

    Also lists recent selections that refused a release only for want of a client route,
    with what this build does for that release type now.
    """
    from types import SimpleNamespace
    from uuid import UUID

    from sqlalchemy import select

    from app.api.acquisition_selections import protocol_readiness
    from app.db.models import AcquisitionTarget, ImportDestination, Operation, User
    from app.domain.destination_defaults import configured_destinations
    from app.importing.destinations import destination_configuration
    from app.importing.naming import fingerprint

    admin = await db.scalar(
        select(User)
        .where(User.role == "admin", User.active.is_(True))
        .order_by(User.created_at, User.id)
        .limit(1)
    )
    if not admin:
        return ["no active administrator; skipped"]
    destinations = []
    for row in await db.scalars(configured_destinations(admin).order_by(ImportDestination.id)):
        config = await destination_configuration(db, row)
        destinations.append(
            SimpleNamespace(
                id=row.id, name=f"{row.medium} {row.backend_path}", revision=fingerprint(config)
            )
        )
    lines, now = [], {}
    for destination in destinations:
        lines.append(f"{destination.name}: {await _routes_here(db, destination.id)}")
    for item in await protocol_readiness(db, admin, destinations):
        kind = "Usenet" if item.protocol == "nzb" else "Torrent"
        now[item.protocol] = item
        state = f"ready, {item.client_name}" if item.ready else f"NOT READY: {item.reason}"
        lines.append(f"{kind} releases: {state}")
        for folder in item.folders:
            lines.append(f"    {folder.name}: {'ready' if folder.ready else folder.reason}")
    refused = {
        "nzb": "No ready Usenet download route",
        "torrent": "No ready torrent download route",
    }
    rows = await db.scalars(
        select(Operation)
        .where(
            Operation.kind == "acquisition.auto-select",
            Operation.status == "held",
            Operation.updated_at >= datetime.now(UTC) - timedelta(days=days),
        )
        .order_by(Operation.updated_at)
    )
    for operation in rows:
        decisions = operation.payload.get("decisions") or []
        for protocol, text in refused.items():
            count = sum(
                any(reason.startswith(text) for reason in item.get("reasons") or [])
                for item in decisions
            )
            if not count:
                continue
            title = (operation.payload.get("work") or {}).get("title") or "?"
            intent = (operation.payload.get("command") or {}).get("intent_id", "?")
            ready = now.get(protocol)
            states = (
                list(
                    await db.scalars(
                        select(AcquisitionTarget.state).where(
                            AcquisitionTarget.intent_id == UUID(str(intent))
                        )
                    )
                )
                if intent != "?"
                else []
            )
            if states and all(state == "satisfied" for state in states):
                # A satisfied request never starts or continues a selection
                # (automatic_selection.context: "Requested media is already available").
                after = "request satisfied: this build downloads nothing"
            elif ready and ready.ready:
                after = f"if searched again, this build sends them to {ready.client_name}"
            else:
                after = f"this build still refuses: {ready.reason if ready else 'unknown'}"
            lines.append(
                f"{str(intent)[:8]} {title}: {count} {protocol} release(s) refused for no "
                f"client route ({str(operation.id)[:8]}); {after}"
            )
    return lines


async def names_section(db):
    """T25-3 (2026-12-19): this build's parser over every release name stored in the
    database: every auto-select decision, and source results still stored, each with the
    catalog book it was found for. Reads only."""
    from sqlalchemy import select

    from app.db.models import Operation, SourceResult

    try:
        from app.domain.release_names import census
    except ImportError:  # an image before test.26
        return None
    pairs, contexts = [], {}

    async def with_context(payload):
        # T34: the catalog facts the matcher uses (requests before test.32 stored none).
        work = (payload or {}).get("work") or {}
        context = (payload or {}).get("match_context")
        if context is None and work.get("id"):
            if work["id"] not in contexts:
                try:
                    from app.domain.book_identity import match_context
                except ImportError:  # an image before test.32
                    return work
                contexts[work["id"]] = await match_context(db, work["id"])
            context = contexts[work["id"]]
        return {**work, "match_context": context}

    rows = await db.execute(
        select(Operation.payload).where(Operation.kind == "acquisition.auto-select")
    )
    for (payload,) in rows:
        work = await with_context(payload)
        for decision in (payload or {}).get("decisions") or []:
            pairs.append(
                (decision.get("title"), work, decision.get("source"), decision.get("authors"))
            )
    rows = await db.execute(
        select(SourceResult.release_snapshot, SourceResult.source_key, Operation.payload).join(
            Operation, Operation.id == SourceResult.operation_id
        )
    )
    for snapshot, source, payload in rows:
        work = await with_context(payload)
        name = (snapshot or {}).get("title") or (snapshot or {}).get("raw_title")
        pairs.append((name, work, source, (snapshot or {}).get("authors")))
    baseline = None
    try:
        import book_match_t35

        def baseline(work):
            # test.35's matcher with this build's catalog context.
            return book_match_t35, work

    except ImportError:
        baseline = None
    import inspect

    if "baseline" not in inspect.signature(census).parameters:  # an image before test.35
        return census(pairs)
    # T38: never fall back silently; a baseline failure is printed as an error line.
    return census(pairs, baseline=baseline)


def _baseline_totals():
    """The earlier totals of this install, next to this file; {} when it has none."""
    import json

    path = Path(__file__).resolve().parent / "baseline_totals.json"
    return json.loads(path.read_text()) if path.is_file() else {}


# The test.35 totals: the T36 regression baseline. Categories not recorded are None.
T35_TOTALS = _baseline_totals()


def report_baseline(section):
    if not section or "baseline" not in section:
        return
    print("\nRegression baseline: test.35 totals vs this build (T36):")
    keys = sorted(set(T35_TOTALS) | set(section["counts"]) | set(section["baseline"]))
    for key in keys:
        old = T35_TOTALS.get(key)
        new = section["counts"].get(key, 0)
        rerun = section["baseline"].get(key, 0)
        mark = "" if old is None or old == new else f"  ({new - old:+d})"
        shown = "not reported" if old is None else old
        print(f"    {key}: test.35 {shown} (test.35 matcher re-run here: {rerun}) -> {new}{mark}")
    changed = section.get("changed") or []
    print(f"    names whose verdict changed (test.35 matcher -> this build): {len(changed)}")
    for row in changed:
        print(f"      {row['book']!r} <- {row['name']!r}")
        print(f"          test.35: {row['before']} ({row.get('why_before', '')[:120]})")
        print(f"          this build: {row['after']} ({row['why'][:160]})")


async def _app_verdict(db, book, cand):
    """One fixture through the app path when the book is in this catalog, else the
    fixture's own record: (verdict, path)."""
    from types import SimpleNamespace

    import fix_cases
    from sqlalchemy import func, select

    from app.db.models import Work
    from app.domain.book_identity import release_verdict

    works = list(
        await db.scalars(
            select(Work)
            .where(func.lower(Work.title) == book.title.lower(), Work.redirect_to.is_(None))
            .limit(5)
        )
    )
    wanted = {a.lower() for a in book.authors}
    work = next((w for w in works if wanted & {a.lower() for a in w.authors or []}), None)
    if work is None:
        return fix_cases.match(cand, book, languages=False), "fixture"
    payload = await request_payload(db, work)
    release = SimpleNamespace(
        title=cand.text,
        raw_title=cand.text,
        authors=list(cand.authors),
        isbn=next(iter(cand.identifiers), None),
        language=cand.language,
        details={},
    )
    verdict = release_verdict(release, payload)
    verdict.facts = facts_of(payload)
    return verdict, "catalog"


async def request_payload(db, work):
    """T37: the work exactly as a request for it carries it (book_sources.identity, as the
    search stores it, plus match_context), so the replay sees what selection sees."""
    from sqlalchemy import select

    from app.db.models import AcquisitionIntent, User
    from app.domain.book_identity import match_context
    from app.domain.book_sources import identity

    owner = await db.scalar(
        select(AcquisitionIntent.owner_id)
        .where(AcquisitionIntent.work_id == work.id)
        .order_by(AcquisitionIntent.created_at.desc())
        .limit(1)
    ) or await db.scalar(select(User.id).where(User.role == "admin").limit(1))
    if owner:
        payload = await identity(db, work, owner)
    else:
        payload = {"id": str(work.id), "title": work.title, "authors": list(work.authors or [])}
    payload["language"] = work.language
    payload["match_context"] = await match_context(db, work.id)
    return payload


def facts_of(payload):
    context = payload.get("match_context") or {}
    return {
        "series": payload.get("series") or [],
        "context_series": context.get("series") or [],
        "known_series": context.get("known_series") or [],
        "series_positions": context.get("series_positions") or {},
        "alternate_titles": context.get("alternate_titles") or [],
        "siblings": len(context.get("siblings") or []),
    }


def facts_expectation(expected, why, text, verdict, path):
    """T40: the expected result follows the decided rule for the
    facts the check actually ran on. U means "no source knows the position"; when the
    catalog record used (with its stored series facts) knows this book's position in the
    series the name states, the rule is: the same number accepts, another refuses."""
    import fix_cases

    if expected != getattr(fix_cases, "U", None) or path != "catalog":
        return expected, why
    stated = re.search(r"book (\d+)", why or "")
    if not stated:
        return expected, why
    facts = getattr(verdict, "facts", None) or {}
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    for entry in [*(facts.get("series") or []), *(facts.get("context_series") or [])]:
        name, position = (
            (entry.get("name"), entry.get("position")) if isinstance(entry, dict) else entry[:2]
        )
        key = [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w != "the"]
        if not position or not key or not set(key) <= words:
            continue
        if str(position).lstrip("0") == stated.group(1).lstrip("0"):
            return True, None
        return False, "series number"
    return expected, why


async def rules_section(db):
    """T36: every decided rule as a named check through the app
    path, so a rule that drops out shows as FAILED."""
    import fix_cases

    out = []
    for name, cases in getattr(fix_cases, "RULES", {}).items():
        bad = []
        for book, cand, expected, why in cases:
            cand = cand if isinstance(cand, fix_cases.Candidate) else fix_cases.Candidate(cand)
            verdict, path = await _app_verdict(db, book, cand)
            expected, why = facts_expectation(expected, why, cand.text, verdict, path)
            agrees = getattr(fix_cases, "agrees", None)
            ok = (
                agrees(verdict, expected, why)
                if agrees
                else not (
                    verdict.accepted is not expected or (why and why not in (verdict.reason or ""))
                )
            )
            if not ok:
                bad.append(
                    {
                        "book": book.title,
                        "name": cand.text,
                        "path": path,
                        "expected": {True: "accept", False: "reject"}.get(expected, str(expected)),
                        "got": (verdict.reason or "accept")
                        + (
                            f" [unconfirmed: {verdict.unconfirmed}]"
                            if getattr(verdict, "unconfirmed", None)
                            else ""
                        ),
                        "facts": getattr(verdict, "facts", None),
                    }  # fmt: skip
                )
        out.append({"rule": name, "ok": not bad, "cases": len(cases), "failed": bad})
    for rule in (_collections_rule, _plain_messages_rule):
        try:
            out.append(await rule(db))
        except ImportError:  # an older build
            pass
    return out


async def _collections_rule(db):
    """T37 (item 6): collection releases are never downloaded, admins included."""
    from app.domain import admin_pick
    from app.domain.automatic_eligibility import NEVER_COLLECTIONS, collection_candidate

    work = {"title": "Magician", "authors": ["Raymond E. Feist"]}
    bad = []
    for name in ("Raymond E. Feist - The Riftwar Saga Box Set", "Riftwar Saga Books 1-3",
                 "Raymond E. Feist - Riftwar Omnibus"):  # fmt: skip
        release = SimpleNamespace(raw_title=name, title=name, tags=[], details={}, coverage=[],
                                  series=[])  # fmt: skip
        if not collection_candidate(release, work):
            bad.append({"book": "Magician", "name": name, "path": "app", "expected": "collection",
                        "got": "not seen as a collection"})  # fmt: skip
    if not admin_pick.hard(NEVER_COLLECTIONS):
        bad.append({"book": "-", "name": "admin fallback", "path": "app",
                    "expected": "no fallback",
                    "got": "an administrator could override"})  # fmt: skip
    return {"rule": "collection releases are never downloaded (no fallback)", "ok": not bad,
            "cases": 4, "failed": bad}  # fmt: skip


async def _plain_messages_rule(db):
    """T37 (the plain-message rule): what members and administrators see is one plain sentence.
    Checked over this build's waiting sentence for every unfinished request's last search
    and over every held import's message."""
    from sqlalchemy import select

    from app.db.models import Operation
    from app.domain import plain_messages, waiting_release

    bad, checked = [], 0
    ops = await db.scalars(
        select(Operation)
        .where(Operation.kind == "acquisition.auto-select", Operation.status == "held")
        .order_by(Operation.created_at.desc())
        .limit(500)
    )
    for op in ops:
        slot = ((op.payload or {}).get("command") or {}).get("slot") or "ebook"
        word = waiting_release.MEDIUM_WORDS["audio" if slot == "audio" else "ebook"]
        text = waiting_release.member_sentence(op, word, op.updated_at)
        checked += 1
        if why := plain_messages.problem(text):
            bad.append({"book": ((op.payload or {}).get("work") or {}).get("title") or "-",
                        "name": text[:160], "path": "request", "expected": "one plain sentence",
                        "got": why})  # fmt: skip
    # T39: the rule checks the text a person sees after this build's
    # rewrite pass (plain_messages.planned), not the text an older build stored.
    rewritten = 0
    for item in await plain_messages.planned(db):
        checked += 1
        rewritten += item["seen"] != item["stored"]
        if why := plain_messages.problem(item["seen"]):
            row = item["row"]
            book = (getattr(row, "expected_metadata", None) or {}).get("title") or "-"
            bad.append({"book": book, "name": (item["seen"] or "")[:160], "path": item["kind"],
                        "expected": "one plain sentence", "got": why})  # fmt: skip
    more = [{"book": "-", "name": f"... {len(bad) - 15} more", "path": "-", "expected": "-",
             "got": "-"}] if len(bad) > 15 else []  # fmt: skip
    return {"rule": f"messages are one plain sentence after the rewrite ("
                    f"{rewritten} stored texts rewritten or refreshed)", "ok": not bad,
            "cases": checked, "failed": bad[:15] + more}  # fmt: skip


def report_rules(rows):
    if rows is None:
        return
    print("\nDecided rules (named checks through the app path, as a request sees it; T37):")
    if isinstance(rows, dict):
        print(f"    error: {rows['error'][:400]}")
        return
    for r in rows:
        print(f"    RULE {r['rule']}: {'ok' if r['ok'] else 'FAILED'} ({r['cases']} cases)")
        for f in r["failed"]:
            print(f"        [{f['path']}] {f['book']!r} <- {f['name']!r}: expected "
                  f"{f['expected']}, got {f['got']}")  # fmt: skip
            if f.get("facts"):  # T37: the catalog facts used, to pin as a fixture
                print(f"          catalog facts: {f['facts']}")


LIVE_SERIES: dict = {}  # work id -> this replay's live series lookup (T39)


# When test.43, the first build that names the project in its User-Agent, was first used.
TEST_43_STARTED = datetime(2026, 12, 22, 15, 55, tzinfo=UTC)


async def _stored_when(db, work_id) -> str:
    """When the running BiblioHound asked, so an old refusal is not read as a new one (T44.1)."""
    from app.db.models import ProviderCache
    from app.domain.series_sources import cache_key

    row = await db.get(ProviderCache, cache_key(work_id))
    if row is None or row.fetched_at is None:
        return "stored by the running BiblioHound"
    side = "before" if row.fetched_at < TEST_43_STARTED else "after"
    return (
        f"stored by the running BiblioHound at {row.fetched_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC, "
        f"{side} the test.43 User-Agent change; asked again after "
        f"{row.expires_at.astimezone(UTC):%Y-%m-%d}"
    )


async def series_section(db):
    """T39: for every book of an open request (and every fix-list
    book in this catalog), which source gives its series position and which found nothing.
    The running BiblioHound's stored lookup is shown; where none is stored yet, this replay asks
    the same sources live (Hardcover only with REPLAY_HARDCOVER_TOKEN; Audible and Wikidata
    need no key), paced and cached, writing nothing. Later sections use stored-or-live
    facts, so they predict what the live build does once its lookup has run."""
    import fix_cases
    from sqlalchemy import func, select

    from app.db.models import AcquisitionIntent, AcquisitionTarget, Work
    from app.domain import series_sources

    limit = int(os.environ.get("REPLAY_SERIES_LIMIT", "300"))
    works = list(
        await db.execute(
            select(Work.id, Work.title, Work.authors)
            .join(AcquisitionIntent, AcquisitionIntent.work_id == Work.id)
            .where(
                AcquisitionIntent.id.in_(
                    select(AcquisitionTarget.intent_id).where(
                        AcquisitionTarget.state.not_in(["satisfied", "cancelled"])
                    )
                )
            )
            .distinct()
        )
    )
    seen = {w.id for w in works}
    for book in {b.title.lower(): b for b, _, _ in fix_cases.CASES}.values():
        for w in await db.execute(
            select(Work.id, Work.title, Work.authors)
            .where(func.lower(Work.title) == book.title.lower(), Work.redirect_to.is_(None))
            .limit(3)
        ):
            if w.id not in seen and {a.lower() for a in book.authors} & {
                a.lower() for a in w.authors or []
            }:
                works.append(w)
                seen.add(w.id)
    direct = series_sources.DirectRequests(
        hardcover_token=os.environ.get("REPLAY_HARDCOVER_TOKEN") or None
    )
    counts, lines = {}, []
    try:
        for n, w in enumerate(sorted(works, key=lambda w: (w.title or "").lower())):
            record = await series_sources.stored(db, [w.id])
            origin = await _stored_when(db, w.id)
            if record is None and n < limit and w.title:
                # T40: the same catalog identity the live job uses (full titles, ISBN/ASIN,
                # linked Hardcover record).
                query = await series_sources.query_for(db, w.id)
                record = await series_sources.lookup(query, direct.requests()) if query else None
                LIVE_SERIES[w.id] = record
                origin = "looked up live by this replay"
            elif record is None:
                origin = f"not looked up (over REPLAY_SERIES_LIMIT={limit})"
            verdict = series_sources.position_source(record)
            kind = verdict.split(" ", 1)[0]
            counts[kind] = counts.get(kind, 0) + 1
            title = (record or {}).get("title")
            extra = f"; full title {title!r}" if title and title != w.title else ""
            who = ", ".join(w.authors or [])
            lines.append(f"{w.title!r} by {who}: {verdict} [{origin}]{extra}")
            for t in (record or {}).get("sources") or []:
                if t["status"] not in {"found"}:
                    why = f" ({t['detail'][:160]})" if t.get("detail") else ""
                    lines.append(f"    {t['source']}: {t['status']}{why}")
    finally:
        await direct.close()
    summary = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
    # T43: the Hardcover result once, at the top.
    hardcover = (
        "skipped (no token)"
        if not direct.token
        else direct.limited.get("hardcover", "token entered; not refused")
    )
    return [
        f"{len(works)} books; position from: {summary or 'none'}",
        f"Hardcover (live lookups): {hardcover}",
    ] + lines


def _use_live_series():
    """Later sections read stored-or-live series facts (in memory only)."""
    from app.domain import series_sources

    original = series_sources.stored

    async def stored(db, work_ids):
        found = await original(db, work_ids)
        if found is None:
            found = next((LIVE_SERIES[w] for w in work_ids if w in LIVE_SERIES), None)
        return found

    series_sources.stored = stored


async def fixlist_section(db):
    """T35: every named fix-list case through the app path (catalog rows ->
    match_context -> release_verdict) when the book is in this catalog, else the fixture."""
    import fix_cases

    rows = []
    for book, cand, expected in fix_cases.CASES:
        cand = cand if isinstance(cand, fix_cases.Candidate) else fix_cases.Candidate(cand)
        verdict, path = await _app_verdict(db, book, cand)
        if path == "fixture":  # the fixture's own record, structured language included
            verdict = fix_cases.match(cand, book)
        rows.append(
            {
                "book": book.title,
                "name": cand.text,
                "expected": "accept" if expected else "reject",
                "got": "accept" if verdict.accepted else "reject",
                "why": (verdict.reason or "")
                + (
                    f"; downloaded, with the note: {verdict.unconfirmed}"
                    if getattr(verdict, "unconfirmed", None)
                    else ""
                ),
                "path": path,
                "facts": getattr(verdict, "facts", None),
            }
        )
    return rows


def report_fixlist(rows):
    if rows is None:
        return
    print("\nFix-list cases through the app path (T35):")
    if isinstance(rows, dict):
        print(f"    error: {rows['error'][:400]}")
        return
    wrong = [r for r in rows if r["got"] != r["expected"]]
    on_catalog = sum(r["path"] == "catalog" for r in rows)
    print(f"    {len(rows)} cases, {on_catalog} with this catalog's records; as expected: "
          f"{len(rows) - len(wrong)}, different: {len(wrong)}")  # fmt: skip
    for r in rows:
        flag = "ok  " if r["got"] == r["expected"] else "DIFF"
        print(f"    {flag} [{r['path']}] {r['book']!r} <- {r['name']!r}: {r['got']}"
              + (f" ({r['why'][:200]})" if r["why"] else ""))  # fmt: skip
        if flag == "DIFF" and r.get("facts"):  # T38: the catalog facts that decided it
            print(f"        catalog facts: {r['facts']}")


async def library_review_section(db):
    """T44: every item in Library review, why it is there, and what
    this build does with it at the next sync. Read-only."""
    try:
        from app.domain.library_review import explain, open_assets, open_read_issues, review_kind
        from app.status_names import group
    except ImportError:
        return ["this build has no Library review explanation"]
    names = group("review")
    entries = [(asset, review_kind(asset)) for asset in await db.scalars(open_assets())]
    entries += [(issue, None) for issue in await db.scalars(open_read_issues())]
    lines, leaving = [], 0
    for row, kind in sorted(entries, key=lambda entry: (entry[0].title or "").casefold()):
        try:
            leaves, why, then = (
                await explain(db, row)
                if kind
                else (False, "the library does not show its files", "stays until it does")
            )
        except Exception as error:  # one unreadable item never hides the others
            leaves, why, then = False, f"error: {type(error).__name__}: {error}", "not decided"
        leaving += leaves
        lines.append(
            f"{'leaves' if leaves else 'stays '} [{names[kind or 'read-issue']}] {row.title!r}"
            f"{f' ({row.medium})' if kind else ''}: {why} -> {then}"
        )
    return [
        f"{len(entries)} in review: {leaving} leave at the next sync, {len(entries) - leaving} stay"
    ] + lines


async def merges_section(db):
    """T44: duplicate records of one book, and which of them the
    hourly job merges. Read-only."""
    try:
        from app.domain.duplicate_books import merge_plan
    except ImportError:
        return ["this build does not merge duplicate records"]
    from app.db.models import User

    async def names(work):
        owner = await db.get(User, work.catalog_owner_id) if work.catalog_owner_id else None
        kind = "public" if work.catalog_public else owner.username if owner else "library"
        return f"{str(work.id)[:8]} ({kind})"

    plan = await merge_plan(db)
    merged = sum(row["why"] is None for row in plan)
    lines = [f"{len(plan)} duplicate records: {merged} merge, {len(plan) - merged} stay apart"]
    for row in sorted(plan, key=lambda row: (row["lead"].title.casefold(), str(row["lead"].id))):
        verb = "merges into" if row["why"] is None else "stays beside"
        lines.append(
            f"{row['source'].title!r} {await names(row['source'])} {verb} "
            f"{await names(row['lead'])}" + (f": {row['why']}" if row["why"] else "")
        )
    try:
        from app.domain.duplicate_books import wrong_merges
    except ImportError:
        return lines
    # T44.1: merges already made, by the hourly job or by hand, that the rule for two library
    # books would refuse now. Read-only; each can be undone from its library copy's history.
    done = await wrong_merges(db)
    lines.append(f"already merged, but two library books by this build's rule: {len(done)}")
    for source, lead, why in done:
        lines.append(
            f"    {source.title!r} {await names(source)} is merged into {await names(lead)}: {why}"
        )
    return lines


# Every status key the cards of this replay show, for the status names line.
SHOWN_STATUSES: set[str] = set()


def _status_names() -> dict[str, str]:
    """key -> name, from the app's one shared list (T44.1); empty for an older build."""
    try:
        from app.status_names import group
    except ImportError:
        return {}
    return {**group("steps"), **group("requests")}


async def _review_counts(db, admin):
    """(line, ok) for each Library review number against the list it opens (T44.1)."""
    from app.api import library_review

    try:
        from app.status_names import group
    except ImportError:
        return []
    names, summary = group("review"), await library_review.summary(admin, db)
    counts = {"needs-matching": summary.needs_matching, "read-issue": summary.read_issues,
              "details": summary.details, "all": summary.total}  # fmt: skip
    found, seen = [], {}
    for kind, count in counts.items():
        ids, offset = [], 0
        while True:
            page = await library_review.review(
                admin, db, kind=kind, library_id=None, q="", reason=None, offset=offset, limit=100
            )
            ids += [str((item.asset or item.read_issue).id) for item in page.items]
            offset += 100
            if offset >= page.total or not page.items:
                break
        seen[kind] = ids
        found.append(
            (f"Library review > {names[kind]}: count {count}, list {len(ids)}", count == len(ids))
        )
    parts = ("needs-matching", "read-issue", "details")
    together = [value for kind in parts for value in seen[kind]]
    line = (
        f"Library review {summary.total} = "
        + " + ".join(f"{names[kind]} {counts[kind]}" for kind in parts)
        + ", each item in one line"
    )
    adds_up = summary.total == sum(counts[kind] for kind in parts)
    found.append((line, adds_up and sorted(together) == sorted(seen["all"])))
    return found


async def old_name_section(db, web: Path | None = None) -> list[str]:
    """Places a person would still read the application's earlier name: the built web app,
    and every stored message as this build shows it."""
    from sqlalchemy import String, cast, select
    from sqlalchemy.dialects.postgresql import JSONB

    from app import brand
    from app.db.models import Base

    old, places = brand.EARLIER_NAME, []
    web = web or Path(__file__).resolve().parents[2] / "apps/web/dist"
    files = [web / "index.html", *sorted((web / "assets").glob("*"))]
    if not files[0].is_file():
        return ["the built web app is not in this image"]
    for path in files:
        if path.suffix in {".html", ".js", ".css", ".svg", ".webmanifest"} and old in (
            path.read_text(encoding="utf-8", errors="replace")
        ):
            places.append(f"web app: {path.name}")

    def left(value, field):
        if isinstance(value, dict):
            return any(left(item, key) for key, item in value.items())
        if isinstance(value, list):
            return any(left(item, field) for item in value)
        # Inside a path or a file name it is a value, not the application's name.
        return (isinstance(value, str) and field in brand.TEXT_FIELDS
                and re.search(rf"(?<![\w/.\\-]){old}(?![\w/.\\-])", value))  # fmt: skip

    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            json = isinstance(column.type, JSONB)
            if not json and column.name not in brand.TEXT_FIELDS:
                continue
            rows = await db.scalars(select(column).where(cast(column, String).contains(old)))
            count = sum(bool(left(brand.current_names(v, column.name), column.name)) for v in rows)
            if count:
                places.append(f"stored: {table.name}.{column.name} ({count})")
    return places


def status_names_line(web: Path | None = None) -> str:
    """T44.1: every status on a card, and every one the built web app shows, is a name of
    the shared list."""
    try:
        from app.status_names import every_name, former_names
    except ImportError:
        return "status names: this build has no shared list"
    outliers = sorted(SHOWN_STATUSES - _status_names().keys())
    # The image holds the built web app, not its source.
    web = web or Path(__file__).resolve().parents[2] / "apps/web/dist"
    bundles = sorted(web.rglob("*.js"))
    for path in bundles:
        code = path.read_text(encoding="utf-8", errors="replace")
        # The list itself is in the bundle too: there a former name is a key ("x": ...). A
        # stored message is only compared with one.
        outliers += [
            f"{name} ({path.name})"
            for name in former_names()
            if " " in name
            and re.search(
                rf"""(?<!startsWith\()["'`]{re.escape(name)}["'`](?!\s*:\s*["'`])""", code
            )
        ]
    where = f"{len(SHOWN_STATUSES)} on cards, " + (
        f"{len(bundles)} web files checked" if bundles else "no built web app here to check"
    )
    if outliers:
        return f"status names: OUTSIDE the shared list: {', '.join(outliers)} ({where})"
    return f"status names: {len(every_name())} names, all from the shared list: ok ({where})"


async def counts_section(db):
    """T43: every Requests tab count and the sidebar number against
    the list it opens (the list endpoint paged to the end), as the first active admin."""
    try:
        from app.api import requests as api_requests
    except ImportError:
        return []
    if not hasattr(api_requests, "tab_total"):
        return ["this build has no shared count path"]
    from sqlalchemy import select

    from app.db.models import User

    admin = await db.scalar(
        select(User).where(User.role == "admin", User.active.is_(True)).order_by(User.created_at)
    )
    if admin is None:
        return ["no active administrator"]
    counts = await api_requests.request_counts(admin, db)
    names = _status_names()
    out, bad = [], 0
    # T44.1: the menu's order; the first four add up to the Requests number.
    order = ["pending", "waiting", "stuck", "review", "all", "downloading", "library",
             "declined", "withdrawn"]  # fmt: skip
    tabs = {key: getattr(counts, key) for key in order if hasattr(counts, key)}
    seen = {}

    def note(ok, line):
        nonlocal bad
        bad += not ok
        out.append(f"{line}: {'ok' if ok else 'DIFFERS'}")

    def name(key):
        return names.get("active" if key == "all" else key, key)

    for status, count in tabs.items():
        items, offset = [], 0
        while offset is not None:
            page = await api_requests.all_requests(
                admin, db, work_id=None, active_only=status == "all", pending_only=False,
                download_ready=False, mine=False, status=None if status == "all" else status,
                sort="newest", q="", offset=offset, limit=100,
            )  # fmt: skip
            items.extend(page.items)
            offset = getattr(page, "next_offset", None)
            if offset is None and len(page.items) == 100 and not getattr(page, "total_bounded", 0):
                offset = page.offset + 100 if page.offset + 100 < page.total else None
        seen[status] = [str(item.id) for item in items]
        for item in items:
            SHOWN_STATUSES.update(getattr(target, "status", "?") for target in item.targets)
        note(count == len(items), f"Requests > {name(status)}: count {count}, list {len(items)}")
    lines = [key for key in order[:4] if key in tabs]
    in_lines = [value for key in lines for value in seen[key]]
    note(
        counts.attention == sum(tabs[key] for key in lines) == len(set(in_lines)),
        f"Requests {counts.attention} = "
        + " + ".join(f"{name(key)} {tabs[key]}" for key in lines)
        + ", each request in one line",
    )
    for line, ok in await _review_counts(db, admin):
        note(ok, line)
    return [f"{'every count equals its list' if not bad else f'{bad} counts DIFFER'}"] + out


async def recent_requests_section(db, since):
    """T35: every request created since ``since`` that BiblioHound has not finished,
    with what this build does and why, in plain English."""
    from collections import Counter
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.db.models import (
        AcquisitionIntent,
        AcquisitionSelection,
        AcquisitionTarget,
        AutomaticImport,
        DownloadAttempt,
        Operation,
        Work,
    )
    from app.domain.book_identity import match_context, release_verdict

    try:
        from app.domain.selection_feedback import release_note
    except ImportError:
        release_note = None
    done = {"satisfied", "cancelled"}
    lines = []
    intents = list(
        await db.scalars(
            select(AcquisitionIntent)
            .where(AcquisitionIntent.created_at >= since)
            .order_by(AcquisitionIntent.created_at)
        )
    )
    for intent in intents:
        targets = list(
            await db.scalars(
                select(AcquisitionTarget).where(AcquisitionTarget.intent_id == intent.id)
            )
        )
        holds = list(
            await db.scalars(
                select(AutomaticImport)
                .join(DownloadAttempt, DownloadAttempt.id == AutomaticImport.attempt_id)
                .join(AcquisitionSelection, AcquisitionSelection.id == DownloadAttempt.selection_id)
                .join(AcquisitionTarget, AcquisitionTarget.id == AcquisitionSelection.target_id)
                .where(
                    AcquisitionTarget.intent_id == intent.id,
                    AutomaticImport.state.in_(["held", "inspecting", "failed"]),
                )
            )
        )
        if all(t.state in done for t in targets) and not holds:
            continue
        work = await db.get(Work, intent.work_id)
        title = work.title if work else "?"
        authors = ", ".join(work.authors or []) if work else ""
        lines.append(
            f"{intent.created_at:%Y-%m-%d} {title!r} by {authors} (request {str(intent.id)[:8]})"
        )
        for t in targets:
            lines.append(f"    {t.slot}: now {t.state}: {t.message}")
        for h in holds:
            lines.append(
                f"    import {str(h.attempt_id)[:8]} {h.state}: {h.message[:200]}"
                " (this build's import verdict: see the import list above)"
            )
        op = await db.scalar(
            select(Operation)
            .where(
                Operation.kind == "acquisition.auto-select",
                Operation.payload["command"]["intent_id"].astext == str(intent.id),
            )
            .order_by(Operation.created_at.desc())
            .limit(1)
        )
        if op is None:
            lines.append("    this build: no release search has run for it yet")
            continue
        decisions = (op.payload or {}).get("decisions") or []
        if not decisions:
            note = release_note(work.metadata_fields) if (release_note and work) else None
            lines.append("    this build: the last search found no releases. " + (note or
                         "Nothing to choose from; automatic search retries."))  # fmt: skip
            continue
        payload = {
            "id": str(intent.work_id),
            "title": title,
            "authors": list(work.authors or []) if work else [],
            "language": work.language if work else None,
            "match_context": await match_context(db, intent.work_id),
        }
        names = Counter()
        others = Counter()
        now_reasons = Counter()
        name_reasons = Counter()
        rechecked = name_only = clean = name_clean = 0
        for d in decisions:
            # T37: this build's own eligibility for the stored release. T38 (item 5): when
            # the source result was deleted (kept 25 minutes), the name-level checks are
            # re-run from the stored name and credits instead of skipping the release.
            try:
                reasons = await this_build_reasons(db, op, d)
            except Exception as error:  # noqa: BLE001 - report, never stop the replay
                reasons = [f"could not re-check: {type(error).__name__}"]
            if reasons is not None:
                rechecked += 1
                clean += not reasons
                for reason in reasons:
                    now_reasons[reason] += 1
            else:
                name_only += 1
                found = name_level_reasons(d, payload)
                name_clean += not found
                for reason in found:
                    name_reasons[reason] += 1
            release = SimpleNamespace(
                title=d.get("release_title") or d.get("title") or "",
                raw_title=d.get("title") or "",
                authors=d.get("authors") or [],
                isbn=None,
                language=None,
                details={},
            )
            verdict = release_verdict(release, payload)
            if verdict.accepted:
                names["names this book"] += 1
                for reason in d.get("reasons") or []:
                    if not reason.lower().startswith(("name check", "title", "author")):
                        others[reason] += 1
            else:
                names[
                    "does not name this book: " + verdict.reason.split(":")[0].split(" (")[0]
                ] += 1
        lines.append(
            f"    this build: {len(decisions)} releases from the last search ({op.status}):"
        )
        for key, count in names.most_common():
            lines.append(f"        {count} {key}")
        if others:
            lines.append(f"        stored reasons from that search ({op.created_at:%Y-%m-%d %H:%M} "
                         "UTC; older builds may have written them): "
                         + "; ".join(f"{r} ({n})" for r, n in others.most_common(4)))  # fmt: skip
        lines.append(f"        THIS BUILD, full re-check of {rechecked} stored releases "
                     f"({clean} would pass every check)"
                     + (": stopped by " + "; ".join(f"{r} ({n})" for r, n in
                        now_reasons.most_common(5)) if now_reasons else ""))  # fmt: skip
        if name_only:
            lines.append(f"        THIS BUILD, name-level re-check of {name_only} releases whose "
                         f"source result was deleted ({name_clean} pass the name checks; size, "
                         "seeders, format and protocol cannot be re-checked without it)"
                         + (": stopped by " + "; ".join(f"{r} ({n})" for r, n in
                            name_reasons.most_common(5)) if name_reasons else ""))  # fmt: skip
        if rechecked and clean:
            lines.append(
                "        verdict: this build would choose one of the fully re-checked "
                "releases at the next search"
            )
        elif name_clean:
            lines.append(
                "        verdict: unknown until the next search (only name checks were "
                "possible); the next hourly search decides with full checks"
            )
        else:
            lines.append("        verdict: this build would choose none of these releases")
    return lines


def name_level_reasons(decision, payload):
    """T38 (item 5): the checks that need only the stored name and credits: the matcher
    (with the unconfirmed series number), collection wording, partial content, and a
    foreign-language marker."""
    from types import SimpleNamespace

    from app.domain import book_match as bm
    from app.domain.book_identity import book_for, release_verdict

    release = SimpleNamespace(
        title=decision.get("release_title") or decision.get("title") or "",
        raw_title=decision.get("title") or "",
        authors=decision.get("authors") or [],
        isbn=None,
        language=None,
        details={},
    )
    out = []
    verdict = release_verdict(release, payload)
    if not verdict.accepted:
        out.append("does not name this book: " + (verdict.reason or "").split(" (")[0])
    elif verdict.unconfirmed:
        out.append("series number not confirmed for this book")
    text = " ".join([release.raw_title, release.title])
    if bm.collection_wording(text) and not book_for(payload).is_collection:
        out.append("a collection (never downloaded)")
    if re.search(r"\b(?:sample|excerpt|preview|part \d+ of \d+)\b", text, re.I):
        out.append("partial content")
    return out


async def this_build_reasons(db, op, decision):
    """This build's automatic-eligibility reasons for one stored release of a search."""
    from uuid import UUID as _UUID

    from app.adapters.source_releases import release_value
    from app.db.models import SourceResult, Version
    from app.domain.automatic_eligibility import eligibility
    from app.domain.book_identity import ensure_match_context, request_work
    from app.domain.release_profiles import ProfileSnapshot

    result_id = decision.get("result_id")
    payload = dict(op.payload or {})
    if payload.get("work", {}).get("id"):
        await ensure_match_context(db, payload, payload["work"]["id"])
    if not result_id or "requirements" not in payload:
        return None
    row = await db.get(SourceResult, _UUID(str(result_id)))
    if row is None or not row.release_snapshot:
        if not decision.get("snapshot"):  # T38: kept with the decision since test.38
            return None
        row = SimpleNamespace(
            source_key=decision["source_key"], release_snapshot=decision["snapshot"]
        )
    rule = payload["requirements"]
    version = await db.get(Version, _UUID(rule["version_id"])) if rule.get("version_id") else None
    profile = payload.get("profile")
    preferences = ProfileSnapshot.model_validate(profile).preferences if profile else None
    if preferences is None:
        return None
    return eligibility(
        release_value(row.source_key, row.release_snapshot),
        request_work(payload),
        rule,
        preferences,
        version=version,
        unattended=True,
    )


def report_names(section, samples=False):
    if section is None:
        return
    print("\nEvidence-first matcher over every stored release name (T33; was T25-3):")
    if "error" in section:
        print(f"    error: {section['error'][:400]}")
        return
    print(f"    distinct (name, book) pairs: {section['total']}")
    for outcome, count in section["counts"].items():
        print(f"    {outcome}: {count}")
    for source, counts in sorted(section["by_source"].items()):
        shown = ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))
        print(f"    by source {source}: {shown}")
    for outcome, rows in section["samples"].items() if samples else ():
        print(f"\n    {len(rows)} random samples, {outcome}:")
        for row in rows:
            print(f"      [{row['source']}] {row['name']!r}")
            print(f"          book {row['book']!r} by {', '.join(row['authors'])}")
            print(f"          tokens: {row['tokens']}")
            if row["why"]:
                print(f"          why: {row['why']}")


async def replay(
    database_url, *, include_all=False, days=365, reinspect=True, wanted=None, since=None
):
    """One result per automatic import, in a read-only transaction that is rolled back.

    With ``wanted`` (a dict), also fills ``wanted["section"]`` with the item 4 preview.
    """
    import decision_path
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.db.models import AutomaticImport

    engine = create_async_engine(
        database_url,
        connect_args={
            "options": "-csearch_path=public,book_queue -cdefault_transaction_read_only=on"
        },
    )
    results = []
    try:
        async with AsyncSession(engine, autoflush=False, expire_on_commit=False) as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            if (await db.scalar(text("SHOW transaction_read_only"))) != "on":
                raise SystemExit("Refusing to run: the connection is not read-only")
            query = select(AutomaticImport).where(
                AutomaticImport.created_at >= datetime.now(UTC) - timedelta(days=days)
            )
            if not include_all:
                query = query.where(AutomaticImport.state.in_(["held", "inspecting"]))
            rows = list(await db.scalars(query.order_by(AutomaticImport.created_at)))
            from app.importing import automatic

            for row in rows:
                # A savepoint per import: a database error (also a refused write) is that
                # import's error line and cannot abort the rest of the read-only replay.
                try:
                    async with db.begin_nested():
                        title, before, decision, source = await replay_one(
                            db, row, reinspect=reinspect
                        )
                except Exception as error:  # report and carry on; never stop half-way
                    title, before, source = "?", row.state, "-"
                    decision = decision_path.Decision("error", f"{type(error).__name__}: {error}")
                # The live per-build recheck (2026-12-12): the same function the
                # 10-second scheduler runs for each hold, so a hold it cannot handle is a
                # replay failure here, before deploy. The closer runs first live, so a hold it
                # closes is never rechecked.
                recheck = None
                closed = (decision.reason or "").startswith("Closed by this build")
                if row.state == "held" and not row.import_run_id and not closed:
                    try:
                        follow = getattr(automatic, "reassigned_review", None)
                        async with db.begin_nested():
                            skip = await automatic.build_recheck_skip(db, row)
                            followed = not skip and follow is not None and await follow(db, row)
                        recheck = f"skipped ({skip})" if skip else "rechecks"
                        if followed:
                            recheck = "rechecks the current administrator review's files"
                    except Exception as error:
                        recheck = f"error: {type(error).__name__}: {error}"
                results.append(
                    {
                        "attempt_id": str(row.attempt_id),
                        "book": title,
                        "before": before,
                        "after": decision.label
                        if decision.outcome in {"hold", "lookup"}
                        else decision.outcome,
                        "gate": decision.gate,
                        "reason": decision.reason,
                        "files": source,
                        "recheck": recheck,
                        "details": list(getattr(decision, "details", []) or []),
                    }
                )
            if wanted is not None:
                wanted["section"] = await wanted_section(db)
                async with db.begin_nested():
                    wanted["copies"] = await copies_section(db)
                async with db.begin_nested():
                    wanted["taken"] = await taken_folder_section(db)
                try:
                    async with db.begin_nested():
                        wanted["names"] = await names_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["names"] = {"error": f"{type(error).__name__}: {error}"}
                try:
                    async with db.begin_nested():
                        wanted["series"] = await series_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["series"] = [f"error: {type(error).__name__}: {error}"]
                try:
                    _use_live_series()
                except ImportError:
                    pass
                try:
                    async with db.begin_nested():
                        wanted["fixlist"] = await fixlist_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["fixlist"] = {"error": f"{type(error).__name__}: {error}"}
                try:
                    async with db.begin_nested():
                        wanted["rules"] = await rules_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["rules"] = {"error": f"{type(error).__name__}: {error}"}
                try:
                    async with db.begin_nested():
                        wanted["recent"] = await recent_requests_section(db, since)
                except Exception as error:  # report, never stop the replay
                    wanted["recent"] = [f"error: {type(error).__name__}: {error}"]
                try:
                    async with db.begin_nested():
                        wanted["counts"] = await counts_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["counts"] = [f"error: {type(error).__name__}: {error}"]
                for name, section in (
                    ("review", library_review_section),
                    ("merges", merges_section),
                    ("old_name", old_name_section),
                ):
                    try:
                        async with db.begin_nested():
                            wanted[name] = await section(db)
                    except Exception as error:  # report, never stop the replay
                        wanted[name] = [f"error: {type(error).__name__}: {error}"]
                try:
                    async with db.begin_nested():
                        wanted["settings"] = await settings_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["settings"] = [f"error: {type(error).__name__}: {error}"]
                try:
                    async with db.begin_nested():
                        wanted["routes"] = await routes_section(db)
                except Exception as error:  # report, never stop the replay
                    wanted["routes"] = [f"error: {type(error).__name__}: {error}"]
            await db.rollback()
    finally:
        await engine.dispose()
    return results


def mount_lines(settings) -> list[str]:
    """T41: the folders this replay reads (download sources,
    libraries, staging, journals), whether each is mounted here, and a warning when
    BiblioHound's secret-key file is visible. The replay needs no file from /config."""
    paths = {}
    for key, path in (settings.import_sources or {}).items():
        paths.setdefault(str(path), f"download source {key}")
    for key, path in (settings.import_destinations or {}).items():
        paths.setdefault(str(path), f"library {key}")
    for key, route in (settings.import_storage_routes or {}).items():
        if key.startswith("retired-"):
            continue
        paths.setdefault(str(route.staging_root), f"staging for {key}")
        if route.journal_root:
            paths.setdefault(str(route.journal_root), f"journal for {key}")
    if settings.import_staging_root:
        paths.setdefault(str(settings.import_staging_root), "staging (default)")
    out = ["Folders this replay reads (mount these read-only at the same paths; nothing else):"]
    for path, what in sorted(paths.items()):
        seen = "mounted" if os.path.isdir(path) else "NOT VISIBLE"  # noqa: ASYNC240
        out.append(f"    {path} ({what}): {seen}")
    visible = [path for path in key_files() if os.path.lexists(path)]  # noqa: ASYNC240
    if visible:
        out.append(f"    WARNING: BiblioHound's secret-key file is visible to the replay "
                   f"({', '.join(visible)}); the replay must not get it (2026-12-20). "
                   "Mount only the folders above.")  # fmt: skip
    else:
        out.append(f"    BiblioHound's secret-key file ({', '.join(key_files())}): not visible, as "
                   "required")  # fmt: skip
    return out


async def route_hold_lines(db, route_holds, moved, unknown):
    """T41: what happens to each import held for the
    library route, with the gate the publication step applies (approval and verified
    route), not only the staging move. The same rules as the live passes."""
    from app.db.models import ImportDestination
    from app.importing.storage import storage_settings

    settings = await storage_settings(db)
    items = await route_holds.plan(db)
    out = [f"Imports held for the library route (approval, verification, staging): {len(items)}"]
    for item in items:
        entry = item["entry"]
        dest = await db.get(ImportDestination, entry.destination_id)
        local = str(settings.import_destinations.get(dest.root_key)) if dest else "?"
        scheduled = route_holds.route_hold(entry.message, route_holds.SCHEDULED)
        carry = "; its approval follows the re-verified route" if item["carry"] else ""
        if item["retry"] and scheduled:
            after = f"retried by the next pass (within 10 minutes){carry}"
        elif item["retry"]:
            after = (
                "retried when a route verification passes (automatic after a staging "
                f"move, or Verify) or by an administrator's Retry import{carry}"
            )
        elif local in moved:
            after = (
                "after the staging move BiblioHound re-verifies the route automatically as "
                "the approving administrator; retried when that passes (now: "
                f"{item['why']})"
            )
        elif local in unknown:
            after = f"depends on the staging move (prediction unknown); now: {item['why']}"
        else:
            after = f"stays held: {item['why']}"
        title = (entry.expected_metadata or {}).get("title") or "-"
        out.append(f"    {str(entry.id)[:8]} {title!r}: {after}")
    return out


async def trace_lines(db):
    """T43: which mechanism moved an import, from its audit trail.
    REPLAY_TRACE_ENTRIES: comma-separated import entry ids or 8-character prefixes."""
    wanted = [v.strip().lower() for v in os.environ.get("REPLAY_TRACE_ENTRIES", "").split(",")]
    wanted = [v for v in wanted if v]
    if not wanted:
        return []
    from sqlalchemy import String, cast, or_, select

    from app.db.models import AuditEvent, ImportEntry

    out = ["Audit trail of the traced imports (REPLAY_TRACE_ENTRIES):"]
    entries = list(
        await db.scalars(
            select(ImportEntry).where(
                or_(*[cast(ImportEntry.id, String).startswith(v) for v in wanted])
            )
        )
    )
    for entry in entries:
        events = list(
            await db.execute(
                select(AuditEvent.created_at, AuditEvent.action)
                .where(AuditEvent.entity_id.in_([entry.id, entry.run_id]))
                .order_by(AuditEvent.created_at)
            )
        )
        trail = "; ".join(f"{at:%m-%d %H:%M} {action}" for at, action in events) or "none"
        out.append(f"    {str(entry.id)[:8]} now {entry.state} ({entry.message[:60]!r}): {trail}")
    return out


async def library_busy_lines(db):
    """T42: published books held or waiting because the library
    changed while BiblioHound confirmed them, with the facts that say why no retry followed."""
    try:
        from app.importing.execution import CONFIRM_BACKOFF, LIBRARY_BUSY
    except ImportError:
        return []
    from sqlalchemy import select, text

    from app.db.models import ImportEntry, Operation

    rows = list(
        await db.scalars(
            select(ImportEntry)
            .where(
                ImportEntry.state.in_(("held", "awaiting-library")),
                ImportEntry.message.in_(LIBRARY_BUSY),
            )
            .order_by(ImportEntry.id)
        )
    )
    out = [f"Published books held or waiting because the library was changing: {len(rows)}"]
    for entry in rows:
        operation = await db.get(Operation, entry.operation_id) if entry.operation_id else None
        job = (
            await db.scalar(
                text("SELECT status::text FROM book_queue.procrastinate_jobs WHERE id=:id"),
                {"id": operation.job_id},
            )
            if operation and operation.job_id
            else None
        )
        tracked = (entry.configuration or {}).get("confirmation") or {}
        if entry.state == "held" and entry.published_at:
            after = "checked again within a minute (held only because the library was busy)"
        elif entry.state == "held":
            after = "stays held: never published"
        else:
            step = min(int(tracked.get("attempts") or 0), len(CONFIRM_BACKOFF) - 1)
            after = (
                "checked again at its next check; then after "
                f"{CONFIRM_BACKOFF[step] // 60} min while it changes"
            )
        title = (entry.expected_metadata or {}).get("title") or "-"
        out.append(f"    {str(entry.id)[:8]} {title!r}: {entry.state}; published "
                   f"{entry.published_at.isoformat() if entry.published_at else 'never'}; "
                   f"its job last changed {getattr(operation, 'updated_at', None) or '-'!s}; "
                   f"next check {(entry.next_check_at or 'none')!s}"
                   f"; job {job or 'none'}; -> {after}")  # fmt: skip
    return out


async def route_request_lines(db):
    """T42: requests whose automatic download stopped at the route
    check, and whether the route pass starts a fresh search."""
    try:
        from app.domain import route_requests
    except ImportError:
        return []
    items = await route_requests.plan(db)
    out = [f"Requests paused at the route check: {len(items)}"]
    for item in items:
        intent = item["intent"]
        after = (
            "searched again by the next pass (within 10 minutes, or right after a Verify)"
            if item["ready"]
            else f"stays paused: {item['why']}"
        )
        message = item["operation"].message[:80]
        out.append(f"    request {str(intent.id)[:8]}: {message!r} -> {after}")
    return out


async def split_lines(db):
    """T42: split collection requests still open, and their book
    requests (each one's state)."""
    try:
        from app.domain.collection_books import close_split
    except ImportError:
        return []
    from uuid import UUID

    from sqlalchemy import select

    from app.db.models import AcquisitionIntent, AcquisitionTarget, Work

    items = await close_split(db, preview=True)
    out = [f"Split collection requests not closed yet: {len(items)} (the next pass closes them)"]
    for item in items:
        intent = await db.get(AcquisitionIntent, item["intent_id"])
        work = await db.get(Work, intent.work_id) if intent else None
        out.append(f"    request {str(item['intent_id'])[:8]} {work.title if work else '-'!r}: "
                   f"slots {item['targets']}; held selection {item['held'][:1]}")  # fmt: skip
        for child in item["requests"]:
            child_intent = await db.get(AcquisitionIntent, UUID(child))
            child_work = await db.get(Work, child_intent.work_id) if child_intent else None
            states = list(
                await db.scalars(
                    select(AcquisitionTarget.state).where(
                        AcquisitionTarget.intent_id == UUID(child)
                    )
                )
            )
            name = child_work.title if child_work else "MISSING"
            out.append(f"        book request {child[:8]} {name!r}: {states or 'no slots'}")
    return out


def staging_paths(folders) -> list[str]:
    """Where staging folders can be, beside and inside each library folder."""
    paths = []
    for folder in dict.fromkeys(str(value) for value in folders if value):
        parent = os.path.dirname(folder)
        paths += [f"{parent}/.book-search-staging", f"{folder}/.book-search-staging",
                  f"{folder}/.book-search-root"]  # fmt: skip
    return list(dict.fromkeys(paths))


async def settings_section(db):
    """T38: BiblioHound's import settings, the staging move it
    makes, Grimmory's library folders (as BiblioHound last read them), the live library check
    the running BiblioHound recorded, collection requests it splits, and stored messages it
    rewrites. Read-only."""
    import json as _json

    from sqlalchemy import select

    from app.db.models import (
        AuditEvent,
        ImportDestination,
        ImportStorageSettings,
        Integration,
        Library,
    )
    from app.importing.storage import storage_settings

    lines = []
    storage = await db.get(ImportStorageSettings, 1)
    settings = await storage_settings(db)
    lines.extend(mount_lines(settings))
    lines.append("Import settings (saved in BiblioHound's database, table import_storage_settings):")
    if storage is None:
        lines.append("    none saved; environment defaults only")
    else:
        lines.append(f"    destinations: {_json.dumps(storage.destinations)}")
        lines.append(f"    staging folder (saved): {storage.staging_root}")
        lines.append(f"    storage routes: {_json.dumps(storage.storage_routes or {})}")
        lines.append(f"    download sources: {_json.dumps(storage.sources or {})}")
    lines.append(f"    BOOK_IMPORT_STAGING_ROOT in this container: "
                 f"{os.environ.get('BOOK_IMPORT_STAGING_ROOT') or 'not set'} (the live "
                 "container's environment is not visible here)")  # fmt: skip
    lines.append(f"    staging in force: {settings.import_staging_root}")
    lines.append("Import destinations and their library folders:")
    grimmory_folders = []
    for row in await db.scalars(
        select(ImportDestination).where(ImportDestination.deleted_at.is_(None))
    ):
        library = await db.get(Library, row.library_id) if row.library_id else None
        integration_id = row.integration_id or (library.integration_id if library else None)
        integration = await db.get(Integration, integration_id) if integration_id else None
        if integration and integration.kind == "grimmory":
            grimmory_folders.append(settings.import_destinations.get(row.root_key))
        backend = (row.probe or {}).get("backend") or {}
        folders = (backend.get("configuration") or {}).get("folders")
        lines.append(
            f"    {row.root_key} ({row.medium}, {row.workflow}, enabled {row.enabled}): "
            f"{integration.kind if integration else '-'} library "
            f"{library.name if library else '-'}; folder as the library sees it "
            f"{row.backend_path!r}; as BiblioHound sees it "
            f"{settings.import_destinations.get(row.root_key)}; library folders last read "
            f"{folders}; watcher {backend.get('watcher_enabled')}"
        )
        try:
            from app.importing.live_check import latest

            live = await latest(db, row.id)
        except ImportError:
            live = None
        lines.append(
            "        live library check by the running BiblioHound: "
            + (f"{live.get('problem') or 'ok'} (at {live.get('checked_at')}, staging "
               f"{live.get('staging')})" if live else
               "none recorded yet (recorded every 10 minutes from test.38 once deployed)")
        )  # fmt: skip
    try:
        from app.importing.staging_repair import plans, predict_move, staging_holds
    except ImportError:
        plans = None
    try:
        from app.importing.staging_repair import Access

        access = Access.from_replay_env()
    except ImportError:
        access = None
    if plans:
        # T39: the same plan the live pass runs, its read-only prediction,
        # and the held imports it retries once staging is beside the library.
        lines.append("Staging moves BiblioHound makes (Grimmory's folder watcher stays on):")
        moved, unknown = set(), set()
        if access is not None:
            lines.append("    writability judged as the live BiblioHound: " + (
                f"PUID {access.uid}, PGID {access.gid}; live mounts "
                + ", ".join(f"{p} {'rw' if rw else 'ro'}" for p, rw in access.mounts)
                if not access.missing else f"unknown parts: {access.missing}"))  # fmt: skip
        for plan in await (plans(db, access) if access else plans(db)) or [None]:
            if plan is None:
                lines.append("    none: no Grimmory library has staging inside it")
                continue
            verdict, why = predict_move(plan, access) if access else predict_move(plan)
            if verdict is True or verdict is False:  # an older build's (ok, why)
                verdict = "MOVE" if verdict else "NO MOVE"
            if verdict == "MOVE":
                moved.add(plan["library"])
            elif verdict == "UNKNOWN":
                unknown.add(plan["library"])
            lines.append(f"    {plan['library']}: staging {plan['staging']} -> {plan['action']}"
                         f"; prediction: {verdict}: {why}")  # fmt: skip
        try:
            from app.importing import route_holds
        except ImportError:
            route_holds = None
        if route_holds is not None:
            lines.extend(await route_hold_lines(db, route_holds, moved, unknown))
        lines.extend(await library_busy_lines(db))
        lines.extend(await trace_lines(db))
        lines.extend(await route_request_lines(db))
        lines.extend(await split_lines(db))
        holds = [] if route_holds is not None else await staging_holds(db)
        if route_holds is None:
            lines.append(f"Imports held only for staging inside the library: {len(holds)}")
        settings_now = await storage_settings(db) if holds else None
        for entry, outside in holds:
            dest = await db.get(ImportDestination, entry.destination_id)
            local = str(settings_now.import_destinations.get(dest.root_key)) if dest else "?"
            after = (
                "retried now"
                if outside
                else (
                    "retried right after the move"
                    if local in moved
                    else "retried after the move if it happens (prediction unknown)"
                    if local in unknown
                    else "stays held: no move"
                )
            )
            try:
                from app.importing.live_check import latest as live_latest
            except ImportError:
                live_latest = None
            live = await live_latest(db, entry.destination_id) if live_latest else None
            other = (live or {}).get("problem")
            if other and "staging" in other.lower():
                other = None  # the staging problem itself, cleared by the move
            title = (entry.expected_metadata or {}).get("title") or "-"
            lines.append(f"    {str(entry.id)[:8]} {title!r}: {after}; then the import step "
                         + (f"stops on the live check's other problem: {other}" if other else
                            "runs (live check by the running BiblioHound shows no other problem"
                            + ("" if live else "; none recorded yet") + ")"))  # fmt: skip
    for path in staging_paths(grimmory_folders):
        try:
            info = os.stat(path)
            kind = "folder" if os.path.isdir(path) else "file"  # noqa: ASYNC240 - replay only
            count = len(os.listdir(path)) if kind == "folder" else info.st_size
            when = datetime.fromtimestamp(info.st_mtime, UTC).strftime("%Y-%m-%d %H:%M")
            unit = "entries" if kind == "folder" else "bytes"
            lines.append(f"    {path}: {kind}, {count} {unit}, device {info.st_dev}, "
                         f"changed {when} UTC")  # fmt: skip
        except OSError as error:
            lines.append(f"    {path}: {type(error).__name__}")
    lines.append("Storage changes recorded (audit events):")
    for event in await db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.action.ilike("organization.%storage%")
            | AuditEvent.action.ilike("organization.staging%")
            | AuditEvent.action.ilike("%destination%")
        )
        .order_by(AuditEvent.created_at)
        .limit(40)
    ):
        lines.append(f"    {event.created_at:%Y-%m-%d %H:%M} {event.action}: "
                     f"{_json.dumps(event.detail)[:300]}")  # fmt: skip
    try:
        from app.domain.collection_books import split_preview
    except ImportError:
        split_preview = None
    if split_preview:
        lines.append("Open collection requests (split into one request per book):")
        for row in await split_preview(db) or [None]:
            if row is None:
                lines.append("    none")
                continue
            lines.append(f"    {row['request'][:8]} {row['title']!r}: {row['action']}"
                         + (f" ({', '.join(row['books'])})" if row["books"] else ""))  # fmt: skip
    try:
        from app.domain.plain_messages import rewrite_stored
    except ImportError:
        rewrite_stored = None
    if rewrite_stored:
        count = await _count_rewrites(db)  # reads only
        lines.append(f"Stored messages the live rewrite pass changes (plain sentence, or a "
                     f"request status refreshed to its real stage): {count['total']}")  # fmt: skip
        for sample in count["samples"]:
            lines.append(f"    {sample}")
    return lines


async def _count_rewrites(db):
    """T39: the same plan the live rewrite pass applies (plain_messages.planned)."""
    from app.domain.plain_messages import planned

    total, samples, refreshed = 0, [], []
    for item in await planned(db):
        if item["seen"] == item["stored"]:
            continue
        total += 1
        line = f"{item['kind']}: {(item['stored'] or '')[:110]!r} -> {item['seen']!r}"
        if item["why"]:
            refreshed.append(line)
        elif len(samples) < 8:
            samples.append(line)
    return {"total": total, "samples": samples + refreshed[:40]}


def report(results):
    for item in results:
        print(f"{item['attempt_id']}  {item['book']}")
        print(f"    now: {item['before']}  ->  this build: {item['after']}  ({item['files']})")
        if item["reason"]:
            print(f"    {item['gate'] or 'reason'}: {item['reason'][:300]}")
        if item.get("recheck"):
            print(f"    build recheck: {item['recheck'][:300]}")
        for line in item.get("details") or []:
            print(f"      {line[:400]}")
    counts = {}
    for item in results:
        key = item["after"].split(":")[0]
        counts[key] = counts.get(key, 0) + 1
    newly_held = [
        item
        for item in results
        if item["after"].startswith("hold") and not item["before"].startswith("held")
    ]
    print(f"\nReplayed {len(results)} automatic imports.")
    print("Summary:", ", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "-")
    print(f"Would newly hold (was not held): {len(newly_held)}")
    failures = [
        item
        for item in results
        if item["after"] == "error" or (item.get("recheck") or "").startswith("error")
    ]
    if failures:
        print(f"REPLAY FAILED: {len(failures)} import(s) with an error line; do not deploy")
    else:
        print("Replay errors: 0")
    return not failures


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--all", action="store_true", help="include completed imports")
    parser.add_argument("--days", type=int, default=365, help="only imports this recent")
    parser.add_argument(
        "--stored-inspection",
        action="store_true",
        help="use the stored inspection instead of re-inspecting the files, as the live "
        "Recheck does",
    )
    parser.add_argument(
        "--samples",
        action="store_true",
        help="add random example names (counts only by default; samples cost reading time)",
    )
    parser.add_argument(
        "--since",
        default="2026-12-19",
        help="list unfinished requests created on or after this day (YYYY-MM-DD)",
    )
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since).replace(tzinfo=UTC)
    _configure()
    wanted = {}
    results = asyncio.run(
        replay(
            os.environ["BOOK_DATABASE_URL"],
            include_all=args.all,
            days=args.days,
            reinspect=not args.stored_inspection,
            wanted=wanted,
            since=since,
        )
    )
    imports_ok = report(results)
    wanted_ok = report_wanted(wanted.get("section"))
    if (wanted.get("section") or {}).get("evidence") is not None:
        report_evidence(wanted["section"]["evidence"])
    report_names(wanted.get("names"), samples=args.samples)
    report_baseline(wanted.get("names"))
    if "series" in wanted:
        print("\nSeries position by source: Hardcover, then Audible, then Wikidata (T39):")
        for line in wanted["series"] or ["none"]:
            print(f"    {line}")
    report_fixlist(wanted.get("fixlist"))
    report_rules(wanted.get("rules"))
    if "recent" in wanted:
        print(f"\nRequests created since {since:%Y-%m-%d} that are not finished (T35):")
        for line in wanted["recent"] or ["    none"]:
            print(f"    {line}")
    if "counts" in wanted:
        print("\nRequest counts against their lists, by their menu names (T44.1):")
        for line in wanted["counts"] or ["none"]:
            print(f"    {line}")
        print(f"\n{status_names_line()}")
    if "old_name" in wanted:
        print(f"old name in user-facing text: {len(wanted['old_name'])}")
        for line in wanted["old_name"]:
            print(f"    {line}")
    if "review" in wanted:
        print("\nLibrary review: why each item is there and what this build does (T44):")
        for line in wanted["review"] or ["none"]:
            print(f"    {line}")
    if "merges" in wanted:
        print("\nDuplicate records of one book (T44):")
        for line in wanted["merges"] or ["none"]:
            print(f"    {line}")
    if "taken" in wanted:
        print("\nHeld imports whose library folder is taken (T17-1):")
        for line in wanted["taken"] or ["none"]:
            print(f"    {line}")
    if "copies" in wanted:
        print("\nLibrary copies BiblioHound imported that the library scan holds for review (T16-1):")
        for line in wanted["copies"] or ["    none"]:
            print(f"    {line}")
    if "settings" in wanted:
        print("\nImport settings, staging, library check, collections, messages (T38):")
        for line in wanted["settings"] or ["none"]:
            print(f"    {line}")
    if "routes" in wanted:
        print("\nDownload clients by release type (item 10):")
        for line in wanted["routes"] or ["none"]:
            print(f"    {line}")
    if not (imports_ok and wanted_ok):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
