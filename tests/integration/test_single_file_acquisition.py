# ruff: noqa: F811
"""Reviewed single-file acquisition through real file publication and fixture ABS."""

import asyncio
import base64
import errno
import hashlib
import json
from contextlib import aclosing
from datetime import UTC, datetime
from uuid import UUID, uuid4

import libtorrent as lt
import pytest
from sqlalchemy import delete, func, select

from app.adapters.mam import release
from app.adapters.torrent_descriptor import inspect_torrent
from app.config import get_settings
from app.db.models import (
    AcquisitionReason,
    AcquisitionReservation,
    AcquisitionSelection,
    AcquisitionTarget,
    AssetContains,
    AuditEvent,
    AutomaticImport,
    AutomaticImportPolicy,
    CatalogAccount,
    DownloadAttempt,
    DownloadFulfillment,
    DownloadIdentityClaim,
    FrozenImportPlan,
    ImportEntry,
    ImportRun,
    Integration,
    LibraryAsset,
    LibraryGrant,
    MetadataSettings,
    NotificationEvent,
    Operation,
    ProviderObject,
    SourceArtifact,
    SourceConnection,
    User,
    Version,
    Work,
    WorkMetadataSource,
)
from app.domain import download_attempts as downloads
from app.importing import automatic, catalog_resolution, execution
from app.jobs.queue import get_queue
from app.security import encrypt_secrets
from tests.catalog_resolution_fixture import resolution_provider  # noqa: F401
from tests.integration.test_acquisition import body, request
from tests.integration.test_acquisition_selections import prepare
from tests.integration.test_download_attempts import Client
from tests.integration.test_download_attempts import start as start_download
from tests.integration.test_download_reviews import (
    admin_client,
    review_account,  # noqa: F401
)
from tests.integration.test_import_destinations import route as destination_route  # noqa: F401
from tests.integration.test_import_destinations import start_probe
from tests.integration.test_import_execution import ready_route  # noqa: F401
from tests.integration.test_import_execution import start as start_import
from tests.integration.test_inspection_matching import edition
from tests.mam_fixture import release_row
from tests.media_fixtures import audio, epub

pytestmark = pytest.mark.integration


def replay_imports():
    """fork/tools/replay_imports.py, the read-only pre-deploy replay (testing rule B)."""
    import importlib.util
    import sys
    from pathlib import Path

    tools = Path(__file__).resolve().parents[2] / "fork" / "tools"
    spec = importlib.util.spec_from_file_location("replay_imports", tools / "replay_imports.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(tools))
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("save_relative", ["", "nested"])
@pytest.mark.parametrize(
    "handoff",
    [
        False,
        True,
        "grant",
        "withdraw",
        "requester",
        "reviewer",
        "automatic",
        "automatic-author-conflict",
        "automatic-one-time-retry",
        "automatic-build-recheck",
        "automatic-reassigned-review",
        "automatic-reassigned-review-follow",
        "automatic-reassigned-review-own",
        "automatic-review-recheck-real-file",
        "automatic-audio",
        "automatic-provider",
        "automatic-provider-audio",
        "automatic-provider-revoked",
        "automatic-provider-rotation",
        "automatic-provider-conflict",
        "automatic-provider-retry",
        "automatic-provider-settings",
        "automatic-unmatched",
        "automatic-linked-audio",
        "automatic-numbered-audio",
        "automatic-selected-one-audio",
        "automatic-selected-prefix-audio",
        "automatic-selected-all-audio",
        "automatic-identified-missing-tags-audio",
        "automatic-subtitle-audio",
        "automatic-linked-ebook",
        "automatic-extra-author",
        "automatic-series-label",
        "automatic-alternate-title",
        "automatic-variant-names",
        "automatic-untagged-name",
        "automatic-obfuscated-font",
        "automatic-old-font-hold",
        "automatic-multiple-isbns",
        "automatic-multiple-isbns-unlisted",
        "automatic-identified-subtitle",
        "automatic-language-alias",
        "automatic-copy-step-hold",
        "automatic-import-step-build-recheck",
        "automatic-old-copy-step-hold",
        "automatic-stalled",
        "automatic-destination-in-library",
        "automatic-destination-other-book",
        "automatic-destination-taken-in-library",
        "automatic-destination-taken-other-book",
        "automatic-manifest",
        "automatic-disable",
        "automatic-sample",
        "automatic-ambiguous",
        "automatic-pending-review",
        "automatic-pending-review-no-isbn",
        "automatic-files-gone",
        "automatic-pending-review-files-gone",
        "automatic-held-files-gone",
        "automatic-library-edited-copy",
        "automatic-library-edited-copy-other-edition",
    ],
)
async def test_single_epub_download_to_confirmed_library_keeps_neighbor_private(
    client,
    admin,
    database,
    ready_route,
    monkeypatch,
    save_relative,
    handoff,
    review_account,
    resolution_provider,
):
    route = ready_route
    if handoff == "automatic-review-recheck-real-file":
        # An earlier build's title rule, which held the live file: only the plain title
        # and a bracketed series note agree (no alternate title, no second part).
        from app.domain.series_identity import title_outside_series_note
        from app.domain.title_matching import request_title_agrees
        from app.importing import linked_download, matching

        real_extra_part = matching.title_with_extra_part
        real_title_agrees = linked_download._title_agrees

        def earlier_title_agrees(value, work, catalog, verified_titles, **options):
            return (
                request_title_agrees(value, work.title, **options)
                or title_outside_series_note(value, catalog) is not None
                or value in verified_titles
            )

        monkeypatch.setattr(matching, "title_with_extra_part", lambda *args, **kwargs: None)
        monkeypatch.setattr(linked_download, "_title_agrees", earlier_title_agrees)
    automatic_mode = isinstance(handoff, str) and handoff.startswith("automatic")
    old = route["plan"]["document"]["groups"][0]
    provider_mode = isinstance(handoff, str) and handoff.startswith("automatic-provider")
    selected_track_count = {
        "automatic-selected-one-audio": 1,
        "automatic-selected-prefix-audio": 2,
        "automatic-selected-all-audio": 3,
    }.get(handoff)
    success = {
        "automatic-library-edited-copy",
        "automatic-library-edited-copy-other-edition",
        "automatic-copy-step-hold",
        "automatic-import-step-build-recheck",
        "automatic-old-copy-step-hold",
        "automatic-selected-all-audio",
        "automatic",
        "automatic-audio",
        "automatic-provider",
        "automatic-provider-audio",
        "automatic-provider-retry",
        "automatic-unmatched",
        "automatic-linked-audio",
        "automatic-numbered-audio",
        "automatic-identified-missing-tags-audio",
        "automatic-subtitle-audio",
        "automatic-linked-ebook",
        "automatic-extra-author",
        "automatic-series-label",
        "automatic-alternate-title",
        "automatic-variant-names",
        "automatic-untagged-name",
        "automatic-obfuscated-font",
        "automatic-old-font-hold",
        "automatic-multiple-isbns",
        "automatic-multiple-isbns-unlisted",
        "automatic-identified-subtitle",
        "automatic-language-alias",
        # Item 3 (2026-12-14): a pending catalog review does not hold a file whose
        # edition identifier, title and authors all agree.
        "automatic-pending-review",
        # Without the identifier the pending edition is never used: the request's own
        # download links to an edition made from the file.
        "automatic-pending-review-no-isbn",
    }
    medium = (
        "audio"
        if selected_track_count
        or handoff
        in {
            "automatic-audio",
            "automatic-provider-audio",
            "automatic-linked-audio",
            "automatic-numbered-audio",
            "automatic-identified-missing-tags-audio",
            "automatic-subtitle-audio",
        }
        else "ebook"
    )
    name = "selected.mp3" if medium == "audio" else "selected.epub"
    numbered_audio = handoff == "automatic-numbered-audio" or bool(selected_track_count)
    track_count = 3 if selected_track_count else 2
    if numbered_audio:
        name = "recording/01.mp3"
    if handoff == "automatic-untagged-name":
        # No title or author tags: the file name names the book (0.9.3 variant rule).
        name = "First Harbour - Morgan, Alex (retail).epub"
    source = route["source"] / save_relative / name
    if medium == "audio":
        audio(
            source,
            tags={
                "language": "en",
                **(
                    {}
                    if handoff in {"automatic-linked-audio", "automatic-subtitle-audio"}
                    else {"isbn": "9781234567897"}
                ),
            },
        )
        seeded = await prepare_audio_route(client, database, route, old["work_id"], source)
        if handoff == "automatic-identified-missing-tags-audio":
            source.unlink()
            audio(source, title="", author="", tags={"isbn": "9781234567897", "language": "en"})
        if numbered_audio:
            source.unlink()
            for number in range(1, track_count + 1):
                audio(
                    source.parent / f"{number:02}.mp3", title="", author="", narrator="", track=""
                )
        if handoff == "automatic-subtitle-audio" or provider_mode:
            async with database() as db, db.begin():
                work = await db.get(Work, UUID(old["work_id"]))
                work.title = "First Harbor: A Love Story"
        if provider_mode:
            async with database() as db, db.begin():
                await db.execute(
                    delete(ProviderObject).where(ProviderObject.id == seeded["provider"])
                )
                await db.execute(
                    delete(WorkMetadataSource).where(WorkMetadataSource.id == seeded["source"])
                )
    else:
        epub(
            source,
            metadata=(
                '<package xmlns="http://www.idpf.org/2007/opf"><metadata '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>First Harbor</dc:title><dc:creator>Alex Morgan</dc:creator>"
                "<dc:language>en</dc:language>"
                "<dc:identifier>9781234567897</dc:identifier>"
                "<dc:identifier>9780306406157</dc:identifier>"
                '</metadata><manifest><item id="chapter" href="chapter.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="chapter"/></spine></package>'
            )
            if handoff in {"automatic-multiple-isbns", "automatic-multiple-isbns-unlisted"}
            else (
                '<package xmlns="http://www.idpf.org/2007/opf"><metadata '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:language>en</dc:language>"
                '</metadata><manifest><item id="chapter" href="chapter.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="chapter"/></spine></package>'
            )
            if handoff == "automatic-untagged-name"
            else None,
            # Variant forms of the catalog's "First Harbor" by "Alex Morgan", with an
            # ISBN that no catalog edition carries (the catalog has no such edition).
            title="1st Harbour"
            if handoff == "automatic-variant-names"
            # Items 6/11 (branch 2): a series label after the complete title.
            else "First Harbor: Book One of the Harbor Lights Trilogy"
            if handoff == "automatic-series-label"
            # Item 5, the live We Are Legion form: alternate title and series label after
            # the plain catalog title, with an ISBN that names the catalog edition.
            else "First Harbor (Lights Over the Water) (Harbor Lights Book 1)"
            if handoff == "automatic-review-recheck-real-file"
            else "First Harbor",
            author="Other Writer"
            if handoff
            in {
                "automatic-author-conflict",
                "automatic-one-time-retry",
                "automatic-build-recheck",
                "automatic-reassigned-review",
                "automatic-reassigned-review-follow",
                "automatic-reassigned-review-own",
                "automatic-held-files-gone",
            }
            else "Alex Morgan; Alfred Mac Adam"
            if handoff == "automatic-extra-author"
            else "Morgan, Alex"
            if handoff == "automatic-variant-names"
            else "Alex Morgan;"
            if handoff in {"automatic", "automatic-unmatched"}
            else "Alex Morgan",
            isbn="9780306406157"
            if handoff == "automatic-variant-names"
            else None
            if handoff == "automatic-extra-author"
            else "9781234567897"
            if automatic_mode
            and handoff not in {"automatic-unmatched", "automatic-pending-review-no-isbn"}
            else None,
            language="en-US"
            if handoff in {"automatic-linked-ebook", "automatic-language-alias"}
            else "en",
            obfuscated_font=handoff in {"automatic-obfuscated-font", "automatic-old-font-hold"},
        )
        if provider_mode:
            # The file's short title leaves out the catalog subtitle and the release
            # names another edition, so the file alone cannot prove the book: the
            # catalog lookup must decide.
            async with database() as db, db.begin():
                work = await db.get(Work, UUID(old["work_id"]))
                work.title = "First Harbor: A Love Story"
    if handoff == "automatic-alternate-title":
        # Item 5 (#79, We Are Legion): the catalog title carries an alternate title in
        # brackets; the file and its ISBN give only the main title.
        async with database() as db, db.begin():
            work = await db.get(Work, UUID(old["work_id"]))
            work.title = "First Harbor (Lights Over the Water)"
    neighbor = source.parent.parent if numbered_audio else source.parent
    epub(neighbor / "unrelated.epub", title="Not part of this torrent")
    original = source.read_bytes()
    pieces = b"".join(
        hashlib.sha1(original[pos : pos + 16384]).digest() for pos in range(0, len(original), 16384)
    )
    raw = lt.bencode(
        {
            b"info": {
                b"name": name.encode(),
                b"length": len(original),
                b"piece length": 16384,
                b"pieces": pieces,
            }
        }
    )
    if numbered_audio:
        contents = {p.name: p.read_bytes() for p in sorted(source.parent.glob("*.mp3"))}
        payload = b"".join(contents.values())
        raw = lt.bencode(
            {
                b"info": {
                    b"name": b"recording",
                    b"files": [
                        {b"length": len(data), b"path": [filename.encode()]}
                        for filename, data in contents.items()
                    ],
                    b"piece length": 16384,
                    b"pieces": b"".join(
                        hashlib.sha1(payload[pos : pos + 16384]).digest()
                        for pos in range(0, len(payload), 16384)
                    ),
                }
            }
        )
    descriptor = await inspect_torrent(raw)
    async with database() as db, db.begin():
        db.add(
            SourceConnection(
                key="mam",
                base_url="https://mam.test",
                encrypted_secrets=encrypt_secrets({"mam_id": "fixture-only"}),
            )
        )
        await db.flush()
        downloader = Integration(
            kind="qbittorrent",
            name="Fixture download client",
            base_url="http://qbit.test",
            encrypted_secrets=encrypt_secrets({"username": "fixture", "password": "fixture"}),
            credential_generation=1,
            status="connected",
            config={
                "save_path": "/downloads" + ("/" + save_relative if save_relative else ""),
                "category": "book-search",
                "mappings": [
                    {
                        "download_root": "/downloads",
                        "source_key": "fixture",
                        "source_path": str(route["source"]),
                    }
                ],
            },
        )
        artifact = SourceArtifact(
            owner_id=UUID(admin["id"]),
            source_key="mam",
            source_id="502",
            source_generation=1,
            sha256=descriptor.artifact_sha256,
            descriptor=descriptor.model_dump(mode="json"),
            encrypted_content=encrypt_secrets({"torrent": base64.b64encode(raw).decode()}),
            release_snapshot=release(
                release_row(
                    id=502,
                    title="First Harbor sample"
                    if handoff == "automatic-sample"
                    # Exercise provider resolution when the saved release alone
                    # cannot corroborate the book's title: it names another subtitle.
                    else "First Harbor: A Winter Tale"
                    if provider_mode
                    else "First Harbor",
                    main_cat=13 if medium == "audio" else 14,
                    filetype="MP3" if medium == "audio" else "EPUB",
                    narrator_info='{"1":"Jordan Lee"}' if medium == "audio" else "{}",
                ),
                datetime.now(UTC),
            ).model_dump(mode="json"),
        )
        db.add_all([downloader, artifact])
        await db.flush()
        downloader_id, artifact_id = str(downloader.id), str(artifact.id)
    wanted = await request(
        client,
        body(
            {"work": old["work_id"]},
            medium,
            **{
                medium + "_library_id": route["library_id"],
                **(
                    {"required_narrators": ["Jordan Lee"]}
                    if medium == "audio" and not numbered_audio
                    else {}
                ),
            },
        ),
    )
    selected_response = await prepare(
        client,
        {
            "intent_id": wanted["request"]["id"],
            "slot": medium,
            "artifact_id": artifact_id,
            "downloader_id": downloader_id,
            "downloader_generation": 1,
            "destination_id": route["destination"]["id"],
            "destination_revision": route["destination"]["revision"],
            "confirmed_work_id": old["work_id"],
            **(
                {
                    "selected_paths": [
                        f"recording/{i:02}.mp3" for i in range(1, selected_track_count + 1)
                    ]
                }
                if selected_track_count
                else {}
            ),
        },
    )
    assert selected_response.status_code == 201, selected_response.text
    owner_client = client
    if automatic_mode:
        if (
            medium == "ebook"
            and not provider_mode
            and handoff
            not in {
                "automatic-linked-ebook",
                "automatic-multiple-isbns-unlisted",
                "automatic-extra-author",
                "automatic-series-label",
                "automatic-variant-names",
                "automatic-untagged-name",
            }
        ):
            catalog_title = (
                "First Harbor: A Journey Through the History of Coastal Life"
                if handoff == "automatic-identified-subtitle"
                else "First Harbor"
            )
            created = await edition(database, work_id=UUID(old["work_id"]), title=catalog_title)
            if handoff in {
                "automatic-pending-review",
                "automatic-pending-review-no-isbn",
                "automatic-pending-review-files-gone",
            }:
                # Live (The Correspondent, Heaven's River, Morning Star): a provider
                # refresh left this edition with a pending metadata review.
                async with database() as db, db.begin():
                    pending_edition = await db.get(ProviderObject, created["provider"])
                    pending_edition.match_status = "needs-review"
            if handoff == "automatic-identified-subtitle":
                async with database() as db, db.begin():
                    (await db.get(Work, UUID(old["work_id"]))).title = catalog_title
        if handoff == "automatic-ambiguous":
            await edition(database, work_id=UUID(old["work_id"]))
        response = await review_account[0].put(
            f"/api/organization/destinations/{route['destination']['id']}/automatic-import",
            json={
                "enabled": True,
                "expected_generation": 0,
                "destination_revision": route["destination"]["revision"],
            },
        )
        assert response.status_code == 200 and response.json()["ready"], response.text
    if provider_mode:
        resolution_provider["medium"] = medium
        resolution_provider["title"] = "First Harbor: A Love Story"
        if handoff == "automatic-provider-conflict":
            resolution_provider["fault"] = "ambiguous"
        if handoff == "automatic-provider-retry":
            resolution_provider["fault"] = "quota"
        async with database() as db, db.begin():
            db.add(
                CatalogAccount(
                    user_id=UUID(admin["id"]),
                    encrypted_token=encrypt_secrets({"token": "requester-catalog-token"}),
                    generation=1,
                )
            )

        async def change_during_lookup():
            async with database() as db, db.begin():
                if handoff == "automatic-provider-revoked":
                    await db.execute(
                        delete(LibraryGrant).where(LibraryGrant.user_id == UUID(admin["id"]))
                    )
                elif handoff == "automatic-provider-rotation":
                    (await db.get(CatalogAccount, UUID(admin["id"]))).generation += 1
                elif handoff == "automatic-provider-settings":
                    db.add(MetadataSettings(id=1, preferences={"automatic_edition_lookup": False}))

        resolution_provider["hook"] = change_during_lookup
    if handoff:
        async with database() as db, db.begin():
            (await db.get(User, UUID(admin["id"]))).role = "member"
            db.add(LibraryGrant(user_id=UUID(admin["id"]), library_id=UUID(route["library_id"])))
    monkeypatch.setattr(get_settings(), "download_dispatch_enabled", True)

    class SelectedClient(Client):
        async def submit(self, content, *, stopped=False, **kwargs):
            assert stopped
            receipt = await super().submit(content, **kwargs)
            self.states[0].state = "stoppedDL"
            for index, file in enumerate(self.states[0].files):
                file.index, file.priority = index, 1
            return receipt

        async def select_files(self, state, expected, paths):
            assert state.association_verified and state.state == "stoppedDL"
            assert {f.relative_path: f.size_bytes for f in state.files} == expected
            for file in self.states[0].files:
                file.priority = int(file.relative_path in paths)
                file.complete = bool(file.priority)

        async def start_transfer(self, key):
            async with database() as db:
                attempt = await db.scalar(select(DownloadAttempt))
                assert attempt.receipt["file_selection_start_attempted"]
            self.states[0].state = "uploading"

    qbit = (SelectedClient if selected_track_count else Client)(
        database, descriptor.model_dump(mode="json")
    )
    qbit.complete = True
    monkeypatch.setattr(downloads, "QbitClient", lambda *args: qbit)
    started = await start_download(client, selected_response.json())
    assert started.status_code == 202, started.text
    if handoff == "automatic-manifest":
        epub(source, title="Changed file size after download", isbn="9781234567897")
    if handoff == "automatic-disable":
        loop = asyncio.get_running_loop()
        original_publish = execution.publish_item

        async def disable():
            async with database() as db, db.begin():
                policy = await db.scalar(select(AutomaticImportPolicy))
                policy.enabled = False
                policy.generation += 1

        def publish(spec, *, checkpoint, publication_guard, **kwargs):
            def before(phase):
                if phase == "prepared":
                    asyncio.run_coroutine_threadsafe(disable(), loop).result(timeout=10)
                checkpoint(phase)

            return original_publish(
                spec, checkpoint=before, publication_guard=publication_guard, **kwargs
            )

        monkeypatch.setattr(execution, "publish_item", publish)
    if handoff == "automatic-linked-audio":
        original_publish = execution.publish_item

        def denied(*args, **kwargs):
            raise PermissionError(errno.EACCES, "private path must not appear", "/private/download")

        monkeypatch.setattr(execution, "publish_item", denied)
    copy_step = {
        "automatic-copy-step-hold": "Source bytes changed since inspection (selected.epub)",
        "automatic-import-step-build-recheck": (
            "Source bytes changed since inspection (selected.epub)"
        ),
        # The exact text 0.9.3-test.1 and earlier wrote for a shared category folder.
        "automatic-old-copy-step-hold": "Completed-download directory identity changed",
    }.get(handoff)
    if copy_step or handoff == "automatic-stalled":
        original_publish = execution.publish_item

        def held_copy(*args, **kwargs):
            if handoff == "automatic-stalled":
                raise execution.capacity.CapacityWait("Waiting for import capacity")
            raise execution.PublicationError(copy_step)

        monkeypatch.setattr(execution, "publish_item", held_copy)
    if handoff == "automatic-old-font-hold":
        # What 0.9.3-test.4 did with font obfuscation: held, notified once.
        from app.importing import inspection as inspection_module

        real_check = inspection_module.check_epub_encryption

        def old_check(*args, **kwargs):
            raise inspection_module.InspectionError(
                "EPUB declares unsupported encrypted resources; review is required"
            )

        monkeypatch.setattr(inspection_module, "check_epub_encryption", old_check)
        await get_queue().run_worker_async(wait=False, concurrency=1)
        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            assert auto.state == "held" and "unsupported encrypted" in auto.message, auto.message
            before = await db.scalar(
                select(func.count(NotificationEvent.id)).where(
                    NotificationEvent.key.like("automatic-held:%")
                )
            )
            assert before == 1
        monkeypatch.setattr(inspection_module, "check_epub_encryption", real_check)
        # Testing rule B: the read-only replay reports what this build would do with
        # the held import (re-inspect the file, import it) and changes nothing.
        async with database() as db:
            held_before = await db.scalar(select(AutomaticImport))
            snapshot_before = (held_before.state, held_before.message, held_before.evidence)
            operations_before = await db.scalar(select(func.count(Operation.id)))
        results = await replay_imports().replay(get_settings().database_url.get_secret_value())
        assert [(item["before"], item["after"], item["files"]) for item in results] == [
            ("held:needs-review", "import", "re-inspected")
        ], results
        # --stored-inspection: what the live Recheck sees without re-inspecting (the
        # stored inspection still has the file held), so it holds again.
        stored = await replay_imports().replay(
            get_settings().database_url.get_secret_value(), reinspect=False
        )
        assert [item["after"].split(":")[0] for item in stored] == ["hold"], stored
        async with database() as db:
            held_after = await db.scalar(select(AutomaticImport))
            assert (held_after.state, held_after.message, held_after.evidence) == snapshot_before
            assert await db.scalar(select(func.count(Operation.id))) == operations_before
        async with database() as db, db.begin():
            await automatic.recheck_font_obfuscation(db)  # on deploy, no manual step
            await automatic.recheck_font_obfuscation(db)  # once only
    destination_case = handoff in {
        "automatic-destination-in-library",
        "automatic-destination-other-book",
        "automatic-destination-taken-in-library",
        "automatic-destination-taken-other-book",
    }
    # T17-1 (2026-12-17; live: a third Jimmy and the Crawler copy): the storage check's
    # wording when an earlier attempt left a receipt, resolved the same way.
    taken = handoff in {
        "automatic-destination-taken-in-library",
        "automatic-destination-taken-other-book",
    }
    in_library = handoff in {
        "automatic-destination-in-library",
        "automatic-destination-taken-in-library",
    }
    if destination_case:
        original_publish = execution.publish_item
        existing_folder = {}

        def occupied(spec, **kwargs):
            # The library folder for this book already exists.
            folder = spec.destination_root / spec.folder
            folder.mkdir(parents=True, exist_ok=True)
            if in_library:
                epub(folder / "First Harbor.epub", title="First Harbor", author="Alex Morgan")
            else:
                epub(folder / "Other.epub", title="Another Shore", author="Sam Lee")
            existing_folder["path"] = folder
            existing_folder["files"] = {p.name: p.read_bytes() for p in folder.iterdir()}
            return original_publish(spec, **kwargs)

        monkeypatch.setattr(execution, "publish_item", occupied)
    if handoff == "automatic-pending-review-files-gone":
        # An earlier build held the pending-review match (live).
        from app.importing import matching

        real_evidence = matching.candidate_evidence

        def earlier_evidence(*args, **kwargs):
            found = real_evidence(*args, **kwargs)
            if matching.PENDING_REVIEW_WAIVED in found.reasons:
                found.reasons.remove(matching.PENDING_REVIEW_WAIVED)
                found.conflicts.append("Resolve this catalog version's pending metadata conflict")
            return found

        monkeypatch.setattr(matching, "candidate_evidence", earlier_evidence)
    if handoff == "automatic-files-gone":
        # Item 3 (2026-12-14): the download client removed the files after they
        # were inspected and before they were imported (live: three held imports).
        real_plan_ready = automatic.plan_ready

        async def files_removed(*args, **kwargs):
            if source.exists():
                source.unlink()
            return await real_plan_ready(*args, **kwargs)

        monkeypatch.setattr(automatic, "plan_ready", files_removed)
    await get_queue().run_worker_async(wait=False, concurrency=1)
    if handoff == "automatic-pending-review-files-gone":
        from app.db.models import DownloadInspection

        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            assert auto.state == "held" and "pending metadata conflict" in auto.message
        # The download client then removed the files; this build is deployed.
        source.unlink()
        monkeypatch.setattr(matching, "candidate_evidence", real_evidence)
        monkeypatch.setattr(get_settings(), "build_version", "0.9.3-test.15")
        results = await replay_imports().replay(get_settings().database_url.get_secret_value())
        assert [item["after"] for item in results] == ["re-download"], results
        assert "files gone from" in results[0]["files"], results
        async with database() as db, db.begin():
            await automatic.recheck_for_build(db)
            auto = await db.scalar(select(AutomaticImport))
            assert auto.state == "inspecting", (auto.message, auto.evidence)
            inspection = await db.get(DownloadInspection, auto.inspection_id)
            assert inspection.state == "ready" and inspection.snapshot  # stored one kept
        await get_queue().run_worker_async(wait=False, concurrency=1)
    if handoff == "automatic-held-files-gone":
        # T15-5 (2026-12-16; live: Mistress/Servant of the Empire, Honoured Enemy): a
        # download held for another reason (here: another author) whose files are then
        # removed is closed and searched for again too, not left held.
        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            assert auto.state == "held" and "authors" in auto.message.lower(), auto.message
        source.unlink()
        monkeypatch.setattr(get_settings(), "build_version", "0.9.3-test.16")
        results = await replay_imports().replay(get_settings().database_url.get_secret_value())
        assert [item["after"] for item in results] == ["re-download"], results
        assert "with them: hold" in results[0]["reason"], results
        async with database() as db, db.begin():
            await automatic.recheck_for_build(db)
        await get_queue().run_worker_async(wait=False, concurrency=1)
    if handoff in {
        "automatic-files-gone",
        "automatic-pending-review-files-gone",
        "automatic-held-files-gone",
    }:
        from app.db.models import ReleaseBlock
        from app.domain import wanted_research

        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            assert auto.state == "importing" and auto.import_run_id is None, auto.message
            assert auto.evidence["closed_dead_hold"] == "files-gone", auto.evidence
            assert "searched for again" in auto.message
            assert not await db.scalar(select(ImportEntry.id))
            assert not await db.scalar(select(func.count(ReleaseBlock.id)))
            assert not await db.scalar(
                select(DownloadIdentityClaim.id).where(DownloadIdentityClaim.active.is_(True))
            )
            gone = await db.scalar(select(AcquisitionSelection))
            assert gone.state == "cancelled" and "searched for again" in gone.message
            target = await db.get(AcquisitionTarget, gone.target_id)
            assert target.state == "wanted", target.message
            reservation = await db.get(AcquisitionReservation, target.reservation_id)
            assert reservation.state == "planned"
            assert await db.scalar(
                select(AuditEvent.id).where(AuditEvent.action == "acquisition.download.files-gone")
            )
            # The hourly re-search picks the request up again (item 4).
            due, _ = await wanted_research.candidates(
                db, datetime.now(UTC), wanted_research.interval(), 10
            )
            assert [row.id for row in due] == [gone.intent_id]
        assert (neighbor / "unrelated.epub").exists()
        assert not list(route["target"].rglob("*.epub"))
        return
    if handoff == "automatic-old-font-hold":
        # A held row whose files were already imported another way (live: Bobiverse,
        # 2026-12-11) is never re-decided by the live Recheck: the replay says "outside".
        async with database() as db, db.begin():
            auto = await db.scalar(select(AutomaticImport))
            saved = auto.state, auto.import_run_id
            auto.state, auto.import_run_id = "held", None  # live: import_started f
        results = await replay_imports().replay(get_settings().database_url.get_secret_value())
        # Builds with the dead-hold closer report that they close it (confirmed import).
        expected = (
            "Closed by this build: These files were already imported"
            if hasattr(automatic, "dead_hold_reason")
            else "These files were already imported"
        )
        assert [(item["after"], item["reason"][: len(expected)]) for item in results] == [
            ("close", expected)
        ], results
        async with database() as db, db.begin():
            auto = await db.scalar(select(AutomaticImport))
            auto.state, auto.import_run_id = saved
    if destination_case:
        from app.importing import entry_holds

        async with database() as db, db.begin():
            auto = await db.scalar(select(AutomaticImport))
            entry = await db.scalar(select(ImportEntry))
            assert entry.state == "held", entry.message
            assert entry.message == entry_holds.DESTINATION_EXISTS
            if taken:
                entry.message = "Destination belongs to another item"
            if in_library:
                # What 0.9.3-test.3 left: held with the old text, notified once.
                auto.state = "held"
                auto.message = (
                    "Stopped at library: Destination exists and belongs to another item. "
                    "To fix: Check the library destination settings and folder access, then "
                    "use Recheck."
                )
                auto.evidence = {
                    **auto.evidence,
                    "hold": entry_holds.entry_record(entry),
                    "entry_hold": str(entry.id),
                    "hold_count": 1,
                }
            pending = await db.scalar(
                select(func.count(NotificationEvent.id)).where(
                    NotificationEvent.routed_at.is_(None)
                )
            )
        if in_library:
            async with database() as db, db.begin():
                # The same book, in the inventory under another catalog record (the
                # inventory gap behind the Not Till We Are Lost hold).
                twin = Work(title="First Harbor", authors=["Alex Morgan"])
                db.add(twin)
                await db.flush()
                twin_version = Version(
                    work_id=twin.id, medium="ebook", title=twin.title, abridged=False
                )
                db.add(twin_version)
                await db.flush()
                present = LibraryAsset(
                    library_id=UUID(route["library_id"]),
                    external_id="existing-first-harbor",
                    version_id=twin_version.id,
                    medium="ebook",
                    state="present",
                    full_content=True,
                )
                db.add(present)
                await db.flush()
                db.add(AssetContains(asset_id=present.id, work_id=twin.id, verified=True))
        if taken:
            # An import started from file review has no automatic import: the requests
            # are found through the download whose files the plan imports.
            async with database() as db:
                held_entry = await db.get(ImportEntry, entry.id)
                version = await db.get(Version, held_entry.version_id)
                through_run = await entry_holds._requests_behind(db, held_entry, None, version)
                through_row = await entry_holds._requests_behind(db, held_entry, auto, version)
                assert [s.id for s, _ in through_run] == [s.id for s, _ in through_row] != []
            # The replay of this build says what the destination check does with it.
            if in_library:
                async with database() as db, db.begin():
                    from app.domain.download_fulfillment import reconcile_work

                    await reconcile_work(db, UUID(old["work_id"]))
                async with database() as db:
                    # Live, the request was satisfied (and told) before this build.
                    pending = await db.scalar(
                        select(func.count(NotificationEvent.id)).where(
                            NotificationEvent.routed_at.is_(None)
                        )
                    )
            wanted_section = {}
            results = await replay_imports().replay(
                get_settings().database_url.get_secret_value(), wanted=wanted_section
            )
            expected = "close" if in_library else "hold"
            assert [line.split(": ")[1] for line in wanted_section["taken"]] == [expected], (
                wanted_section["taken"]
            )
            if in_library:
                assert [item["after"] for item in results] == ["close"], results
        async with database() as db, db.begin():
            await entry_holds.scheduler_pass(db)  # on deploy, no manual step
            await entry_holds.scheduler_pass(db)
        async with database() as db:
            auto = await db.get(AutomaticImport, auto.id)
            entry = await db.get(ImportEntry, entry.id)
            folder = existing_folder["path"]
            # Nothing overwritten, the download left where it is.
            assert {p.name: p.read_bytes() for p in folder.iterdir()} == existing_folder["files"]
            assert source.exists()
            if in_library:
                assert entry.state == "skipped", entry.message
                assert not entry.reserved
                assert entry.message.startswith("Already available in your library")
                assert auto.state == "importing" and auto.evidence.get("finished")
                assert "hold" not in auto.evidence, auto.evidence
                assert auto.message.startswith("Already available in your library")
                assert (await db.get(Operation, auto.operation_id)).status == "completed"
                target = await db.scalar(select(AcquisitionTarget))
                assert target.state == "satisfied" and target.satisfied_asset_id
                # Existing hold resolved with no new notification.
                sent = await db.scalars(
                    select(NotificationEvent.key).where(NotificationEvent.routed_at.is_(None))
                )
                quiet = await db.scalar(
                    select(func.count(NotificationEvent.id)).where(
                        NotificationEvent.key.like("available:%"),
                        NotificationEvent.routed_at.is_not(None),
                    )
                )
                # Taken (T17-1): the request was told before, so no quiet copy is needed.
                assert len(list(sent)) == pending and quiet == (0 if taken else 1)
            else:
                assert auto.state == "held", auto.message
                hold = auto.evidence["hold"]
                assert hold["code"] == "library-folder-other-book", hold
                reason = hold["reason"]
                assert '"Another Shore" by Sam Lee' in reason
                assert '"First Harbor" by Alex Morgan' in reason
                assert source.name in reason and str(folder) in reason, reason
                assert "Check the library destination settings" not in auto.message
                assert hold["fix"].startswith("Move or rename that folder"), hold
                assert auto.message.startswith("Stopped at ") and ";" in auto.message
                held = await db.scalars(
                    select(NotificationEvent.key).where(
                        NotificationEvent.key.like("automatic-held:%")
                    )
                )
                assert list(held) == [f"automatic-held:{auto.id}:1"]
        return
    if copy_step or handoff == "automatic-stalled":
        from app.importing import entry_holds

        covered = "Covered by the automatic import hold notification"

        async def sent_holds(db):
            events = await db.scalars(
                select(NotificationEvent).where(
                    NotificationEvent.event_type.in_(["operation.held", "operation.failed"])
                )
            )
            return [event for event in events if event.payload["message"] != covered]

        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            entry = await db.scalar(select(ImportEntry))
        if handoff == "automatic-stalled":
            assert entry.state == "queued" and auto.state == "importing", entry.message
            async with database() as db, db.begin():
                # An import that started long ago is not a stall: the clock is the step's.
                started = await db.get(Operation, auto.operation_id)
                started.updated_at = datetime.now(UTC) - entry_holds.STALL_AFTER * 3
            async with database() as db, db.begin():
                await entry_holds.scheduler_pass(db)  # not yet: the step is recent
                assert (await db.get(AutomaticImport, auto.id)).state == "importing"
                step = await db.get(Operation, entry.operation_id)
                step.updated_at = datetime.now(UTC) - entry_holds.STALL_AFTER * 1.5
            async with database() as db, db.begin():
                await entry_holds.scheduler_pass(db)
                await entry_holds.scheduler_pass(db)  # one hold, one notification
                auto = await db.get(AutomaticImport, auto.id)
                hold = auto.evidence["hold"]
                assert auto.state == "held" and hold["stage"] == "library", auto.message
                assert hold["code"] == "library-confirmation-stalled"
                assert "Waiting for import capacity" in hold["reason"]
                assert auto.message.startswith("Stopped at library: The library did not confirm")
                assert [event.key for event in await sent_holds(db)] == [
                    f"automatic-held:{auto.id}:1"
                ]
            return
        if handoff == "automatic-old-copy-step-hold":
            # What 0.9.3-test.1 left behind: the entry held, its automatic import still
            # "importing" with no hold reason and no notification.
            async with database() as db, db.begin():
                auto = await db.get(AutomaticImport, auto.id)
                auto.state, auto.message = "importing", automatic.importer_message({})
                auto.evidence = {
                    key: value
                    for key, value in auto.evidence.items()
                    if key not in {"hold", "entry_hold", "hold_count"}
                }
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.key.like("automatic-held:%"))
                )
                # Started long ago, and the held step is old as well (0.9.3-test.2 bug:
                # the re-queued step was held as a stall in the same scheduler pass).
                started = await db.get(Operation, auto.operation_id)
                started.updated_at = datetime.now(UTC) - entry_holds.STALL_AFTER * 3
                step = await db.get(Operation, entry.operation_id)
                step.updated_at = datetime.now(UTC) - entry_holds.STALL_AFTER * 3
            monkeypatch.setattr(execution, "publish_item", original_publish)
            async with database() as db, db.begin():
                # What the 10-second download scheduler runs after the deploy.
                await entry_holds.scheduler_pass(db)
                await entry_holds.scheduler_pass(db)
                entry = await db.get(ImportEntry, entry.id)
                assert entry.state == "queued", entry.message
                assert entry.message == entry_holds.REQUEUE_MESSAGE
                assert (await db.get(AutomaticImport, auto.id)).state == "importing"
                assert not await sent_holds(db)
            await get_queue().run_worker_async(wait=False, concurrency=1)
            async with database() as db, db.begin():
                auto = await db.get(AutomaticImport, auto.id)
                assert (await db.get(ImportEntry, entry.id)).state == "confirmed"
                assert auto.evidence.get("finished"), (auto.message, auto.evidence)
                # A false hold left by 0.9.3-test.2 on a confirmed import.
                auto.state = "held"
                auto.message = "Stopped at library: The library did not confirm the book"
                auto.evidence = {
                    **{k: v for k, v in auto.evidence.items() if k != "finished"},
                    "hold": entry_holds.entry_record(entry, stalled=True),
                    "entry_hold": str(entry.id),
                    "hold_count": 1,
                }
            async with database() as db, db.begin():
                await entry_holds.scheduler_pass(db)  # cleared on deploy, no manual step
                await entry_holds.scheduler_pass(db)
                auto = await db.get(AutomaticImport, auto.id)
                assert auto.state == "importing" and "hold" not in auto.evidence
                assert auto.message.startswith("Imported: Available in"), auto.message
                assert (await db.get(Operation, auto.operation_id)).status == "completed"
                assert not await sent_holds(db)  # no "resolved" or other notification
        else:
            assert entry.state == "held" and entry.message == copy_step
            assert auto.state == "held", (auto.message, auto.evidence)
            hold = auto.evidence["hold"]
            assert (hold["stage"], hold["code"]) == ("import", "source-changed"), hold
            assert "selected.epub" in hold["reason"] and hold["fix"]
            assert auto.message.startswith("Stopped at import: Source bytes changed")
            assert auto.evidence["entry_hold"] == str(entry.id)
            async with database() as db:
                assert [event.key for event in await sent_holds(db)] == [
                    f"automatic-held:{auto.id}:1"
                ]
                quiet = await db.scalar(
                    select(NotificationEvent).where(
                        NotificationEvent.key == f"import_entries:{entry.id}:operation.held"
                    )
                )
                assert quiet.routed_at and quiet.payload["message"] == covered
            rows = await review_account[0].get("/api/requests", params={"status": "review"})
            assert rows.status_code == 200, rows.text
            shown = [
                target["hold"]
                for item in rows.json()["items"]
                for target in item["targets"]
                if target.get("hold")
            ]
            assert shown and shown[0]["stage"] == "import", rows.json()
            # T25-5 (Midkemia and Serpentwar): an administrator gets the link
            # to the held download in file review, through the request list itself.
            held = [
                target
                for item in rows.json()["items"]
                for target in item["targets"]
                if target.get("hold")
            ]
            assert "file review" in held[0]["hold"]["fix"], held[0]
            assert held[0]["review_path"] == (
                f"/organization/inspections?inspection={auto.inspection_id}"
            ), held[0]
            monkeypatch.setattr(execution, "publish_item", original_publish)
            if handoff == "automatic-import-step-build-recheck":
                # T15-1 (2026-12-16; live: The Correspondent, Heaven's River,
                # Morning Star, We Are Legion): an import held at the import step was
                # never retried by a deploy, and the replay only said "outside". Each
                # build now retries it once, and the replay says what that retry does.
                url = get_settings().database_url.get_secret_value()
                monkeypatch.setattr(get_settings(), "build_version", "0.9.3-test.16")
                async with database() as db, db.begin():
                    version = await db.get(Version, entry.version_id)
                    saved_title = version.title
                    version.title = f"{saved_title}: Retitled"
                results = await replay_imports().replay(url)
                assert [item["after"] for item in results] == ["hold:import-step-held"], [
                    (item["after"], item["reason"]) for item in results
                ]
                assert "Catalog version identity changed" in results[0]["reason"], results
                assert any(
                    "queued again, then stopped by" in line for line in results[0]["details"]
                ), results
                async with database() as db, db.begin():
                    (await db.get(Version, entry.version_id)).title = saved_title
                results = await replay_imports().replay(url)
                assert [item["after"] for item in results] == ["import"], results
                assert "Import step retried by this build" in results[0]["reason"], results
                async with database() as db, db.begin():
                    await automatic.recheck_for_build(db)
                    auto = await db.get(AutomaticImport, auto.id)
                    assert auto.state == "importing" and "hold" not in auto.evidence
                    assert auto.evidence["build_recheck"] == "0.9.3-test.16"
                    entry = await db.get(ImportEntry, entry.id)
                    assert entry.state == "queued", entry.message
                async with database() as db, db.begin():
                    await automatic.recheck_for_build(db)  # once per build
                    assert (await db.get(ImportEntry, entry.id)).state == "queued"
            else:
                # Recheck on the request retries the held copy step.
                async with database() as db, db.begin():
                    attempt = await db.get(DownloadAttempt, auto.attempt_id)
                    assert await automatic.retry_held(db, attempt)
                    auto = await db.get(AutomaticImport, auto.id)
                    assert auto.state == "importing" and "hold" not in auto.evidence
        await get_queue().run_worker_async(wait=False, concurrency=1)
        if handoff in {"automatic-copy-step-hold", "automatic-import-step-build-recheck"}:
            async with database() as db:
                auto = await db.get(AutomaticImport, auto.id)
                assert auto.evidence.get("finished") and "entry_hold" not in auto.evidence
                assert auto.message.startswith("Imported: Available in"), auto.message
                assert [event.key for event in await sent_holds(db)] == [
                    f"automatic-held:{auto.id}:1"
                ]
    if handoff == "automatic-linked-audio":
        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            entry = await db.scalar(select(ImportEntry))
            assert entry is not None, (auto.message, auto.evidence)
            run = await db.get(ImportRun, entry.run_id)
            assert entry.state == "held" and "EACCES" in entry.message
            assert "/private" not in entry.message
        reviewer = review_account[0]
        endpoint = f"/api/organization/inspections/{auto.inspection_id}"
        context = await reviewer.get(endpoint)
        assert context.status_code == 200, context.text
        assert context.json()["plan_id"] == str(run.plan_id)
        assert context.json()["download"]["state"] == "held"
        assert context.json()["download"]["work_id"] == old["work_id"]
        assert not context.json()["download"]["can_retry"]  # Retry the existing entry.
        assert (await owner_client.get(endpoint)).status_code == 403
        # The held copy step is shown on the request.
        assert auto.state == "held" and auto.evidence["entry_hold"] == str(entry.id)
        assert auto.message.startswith("Stopped at ")
        monkeypatch.setattr(execution, "publish_item", original_publish)
        retried = await reviewer.post(
            f"/api/organization/imports/{run.id}/entries/{entry.id}/retry"
        )
        assert retried.status_code == 202, retried.text
        async with database() as db:
            # Retrying the entry from the import page puts the request back to importing.
            assert (await db.get(AutomaticImport, auto.id)).state == "importing"
        await get_queue().run_worker_async(wait=False, concurrency=1)
        context = (await reviewer.get(endpoint)).json()
        assert context["download"]["state"] == "complete", context
        assert context["plan_id"] == str(run.plan_id)
    if handoff == "automatic-provider-retry":
        async with database() as db, db.begin():
            auto = await db.scalar(select(AutomaticImport))
            resolved = await db.get(Operation, UUID(auto.evidence["catalog_resolution"]))
            assert resolved.status == "retrying" and resolved.payload["attempts"] == 1
            assert not await db.scalar(select(ImportRun.id))
            old_job = (await db.get(Operation, auto.operation_id)).job_id
            await automatic.recover(db, auto.id)
            assert (await db.get(Operation, auto.operation_id)).job_id == old_job
        resolution_provider["fault"] = None
        await asyncio.gather(*(catalog_resolution.resolve(resolved.id) for _ in range(2)))
        await get_queue().run_worker_async(wait=False, concurrency=1)
    if automatic_mode and handoff not in success:
        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            if handoff == "automatic-disable":
                entries = list(await db.scalars(select(ImportEntry)))
                assert len(entries) == 1 and entries[0].state == "held"
            else:
                assert auto.state == "held", auto.message
                assert not await db.scalar(select(ImportEntry.id))
            assert not await db.scalar(select(DownloadFulfillment.id))
        assert qbit.calls.count("submit") == 1 and not list(route["target"].rglob("*.epub"))
        if selected_track_count:
            assert "Audio files from this recording were omitted" in str(auto.evidence)
            assert not list(route["target"].rglob("*.mp3"))
            assert not list(route["target"].rglob("*.m4b"))
            assert {p.name: p.read_bytes() for p in source.parent.glob("*.mp3")} == contents
            assert not (await owner_client.get(f"/api/catalog/works/{old['work_id']}")).json()[
                "availability"
            ]["owned"]
        if handoff == "automatic-author-conflict":
            # 0.9.3 structured hold reason: stage, exact reason with the file's values, fix.
            hold = auto.evidence["hold"]
            assert hold["stage"] == "import" and hold["fix"], hold
            assert '"Other Writer"' in hold["reason"] and "selected.epub" in hold["reason"]
            assert '"First Harbor" by Alex Morgan' in hold["reason"]
            assert auto.message.startswith("Stopped at import: ") and ";" in auto.message
            # 0.9.3 step 6: one notification for this hold, saying stage, reason and fix.
            async with database() as db:
                held_events = list(
                    await db.scalars(
                        select(NotificationEvent).where(
                            NotificationEvent.event_type.in_(["operation.held", "operation.failed"])
                        )
                    )
                )
            covered = "Covered by the automatic import hold notification"
            sent = [event for event in held_events if event.payload["message"] != covered]
            assert [event.key for event in sent] == [f"automatic-held:{auto.id}:1"]
            # The operations behind the hold take their trigger keys without delivery.
            assert all(
                event.routed_at for event in held_events if event.payload["message"] == covered
            )
            held_events = sent
            assert "Stopped at import: " in held_events[0].payload["message"]
            assert ";" in held_events[0].payload["message"]
            context = await review_account[0].get(
                f"/api/organization/inspections/{auto.inspection_id}"
            )
            assert context.status_code == 200, context.text
            assert (
                "The files name a different author" in context.json()["download"]["file_conflicts"]
            )
            assert context.json()["download"]["destination_id"] == route["destination"]["id"]
        if handoff == "automatic-build-recheck":
            # 2026-12-11: each deployed build re-decides eligible holds once, with
            # re-inspection; the same reason sends no second notification, a changed one
            # does. Then holds with nothing left to do close quietly.
            from app.db.models import DownloadInspection

            async def sent():
                async with database() as db:
                    events = await db.scalars(
                        select(NotificationEvent).where(
                            NotificationEvent.key.like("automatic-held:%")
                        )
                    )
                    return sorted(event.key for event in events)

            async def recheck(build, authors=None):
                monkeypatch.setattr(get_settings(), "build_version", build)
                async with database() as db, db.begin():
                    if authors:
                        (await db.get(Work, UUID(old["work_id"]))).authors = authors
                    await automatic.recheck_for_build(db)
                    await automatic.recheck_for_build(db)  # once per build
                    auto = await db.scalar(select(AutomaticImport))
                    assert auto.state == "inspecting", (auto.message, auto.evidence)
                    assert auto.evidence["build_recheck"] == build
                    inspection = await db.get(DownloadInspection, auto.inspection_id)
                    assert inspection.state == "queued"  # re-inspected by this build
                await get_queue().run_worker_async(wait=False, concurrency=1)
                async with database() as db:
                    return await db.scalar(select(AutomaticImport))

            first = f"automatic-held:{auto.id}:1"
            assert await sent() == [first]
            auto = await recheck("0.9.3-test.8")  # same reason: held, no notification
            assert auto.state == "held" and "quiet_recheck" not in auto.evidence, auto.message
            assert await sent() == [first]
            async with database() as db, db.begin():
                await automatic.recheck_for_build(db)  # nothing left for this build
                assert (await db.scalar(select(AutomaticImport))).state == "held"
            auto = await recheck("0.9.3-test.9", ["Third Writer"])  # reason changed
            # T38: the names are in the hold's Details (record), not the plain sentence.
            assert auto.state == "held", auto.message
            assert "Third Writer" in auto.evidence["hold"]["reason"], auto.evidence["hold"]
            assert await sent() == [first, f"automatic-held:{auto.id}:2"]
            auto = await recheck("0.9.3-test.10", ["Other Writer"])  # fixed: imports
            assert auto.state == "importing", (auto.message, auto.evidence)
            async with database() as db:
                entries = list(await db.scalars(select(ImportEntry)))
                assert len(entries) == 1 and entries[0].state == "confirmed"
            # Dead holds (live: Bobiverse, Zombie Rules, Wells). The same import shown held
            # without a started import: its files are imported and library-confirmed.
            for case, detach in (("already-imported", False), ("in-library", True)):
                async with database() as db, db.begin():
                    auto = await db.scalar(select(AutomaticImport))
                    auto.state, auto.import_run_id = "held", None
                    auto.evidence = {
                        key: value
                        for key, value in auto.evidence.items()
                        if key not in {"finished", "dead_hold_checked", "closed_dead_hold"}
                    }
                    if detach:  # only the request's own state can close it now
                        auto.inspection_id = None
                async with database() as db, db.begin():
                    await automatic.close_dead_holds(db)
                    auto = await db.scalar(select(AutomaticImport))
                    assert auto.state == "importing", (case, auto.message)
                    assert auto.evidence["closed_dead_hold"] == case
                    assert auto.message.startswith("Closed: ") and "hold" not in auto.evidence
                    operation = await db.get(Operation, auto.operation_id)
                    assert operation.status == "completed"
            assert await sent() == [first, f"automatic-held:{auto.id}:2"]  # closed quietly
        if handoff == "automatic-review-recheck-real-file":
            # The live sequence end to end (2026-12-12): held by the old rule, an
            # administrator opens a review, this build is deployed. The replay must say what
            # the live recheck then does, through the same review-recheck import path.
            from tests.integration.test_download_reviews import claim, proposal

            assert auto.evidence["hold"]["code"] == "file-identity", auto.evidence["hold"]
            reviewer_client, _ = await admin_client(database, "second-reviewer")
            claimed = await claim(reviewer_client, await proposal(reviewer_client))
            assert claimed.status_code == 202, claimed.text
            await get_queue().run_worker_async(wait=False, concurrency=1)
            monkeypatch.setattr(matching, "title_with_extra_part", real_extra_part)
            monkeypatch.setattr(linked_download, "_title_agrees", real_title_agrees)
            url = get_settings().database_url.get_secret_value()
            [result] = await replay_imports().replay(url)
            assert result["after"] == "import", result
            assert result["recheck"].startswith("rechecks the current administrator"), result
            monkeypatch.setattr(get_settings(), "build_version", "0.9.3-test.12")
            async with database() as db, db.begin():
                await automatic.recheck_for_build(db)
            await get_queue().run_worker_async(wait=False, concurrency=1)
            async with database() as db:
                auto = await db.scalar(select(AutomaticImport))
                assert auto.state == "importing", (auto.message, auto.evidence)
                entries = list(await db.scalars(select(ImportEntry)))
                assert len(entries) == 1 and entries[0].state == "confirmed"
            await reviewer_client.aclose()
        if handoff in {"automatic-reassigned-review-follow", "automatic-reassigned-review-own"}:
            # Live (We Are Legion): an administrator opened a review for the held
            # download, which retired the hold's own review and inspection, so the per-build
            # recheck skipped it forever. Item 5: the recheck follows the current review's
            # files while the administrator has not worked on them, and imports when this
            # build's rules accept the book.
            from app.db.models import DownloadHandoff, DownloadInspection
            from tests.integration.test_download_reviews import claim, proposal

            own = handoff == "automatic-reassigned-review-own"
            if own:
                # The approver opens the review again after its inspection failed.
                async with database() as db, db.begin():
                    auto = await db.scalar(select(AutomaticImport))
                    (await db.get(DownloadInspection, auto.inspection_id)).state = "failed"
                reviewer_client = review_account[0]
            else:
                # Another administrator takes the review over (a new review and inspection).
                reviewer_client, _ = await admin_client(database, "second-reviewer")
            claimed = await claim(reviewer_client, await proposal(reviewer_client))
            assert claimed.status_code == 202, claimed.text
            await get_queue().run_worker_async(wait=False, concurrency=1)
            async with database() as db:
                auto = await db.scalar(select(AutomaticImport))
                stale = auto.inspection_id
                current = await db.scalar(select(DownloadHandoff).where(DownloadHandoff.active))
                assert current.inspection_id != stale
                assert (await db.get(DownloadInspection, current.inspection_id)).state == "ready"
                # The replay reports the follow instead of a skip.
                assert await automatic.build_recheck_skip(db, auto) is None
                assert (await automatic.reassigned_review(db, auto)).id == current.inspection_id
            url = get_settings().database_url.get_secret_value()
            results = await replay_imports().replay(url)
            assert results[0]["recheck"].startswith("rechecks the current administrator"), results
            monkeypatch.setattr(get_settings(), "build_version", "0.9.3-test.11")
            async with database() as db, db.begin():
                # This build's rules accept the file (the catalog author now matches it).
                (await db.get(Work, UUID(old["work_id"]))).authors = ["Other Writer"]
                await automatic.recheck_for_build(db)
                auto = await db.scalar(select(AutomaticImport))
                if own:
                    # The approver's own review: its files are used as they are.
                    assert auto.state == "inspecting", (auto.message, auto.evidence)
                    assert auto.inspection_id == current.inspection_id
                else:
                    # Another administrator's review: the automatic import claims it back
                    # as the approver, with a fresh inspection.
                    assert auto.state == "queued", (auto.message, auto.evidence)
                    assert auto.inspection_id is None
                assert auto.evidence["followed_review"] == {
                    "from_inspection": str(stale),
                    "to_inspection": str(current.inspection_id) if own else None,
                }
            await get_queue().run_worker_async(wait=False, concurrency=1)
            async with database() as db:
                auto = await db.scalar(select(AutomaticImport))
                assert auto.state == "importing", (auto.message, auto.evidence)
                entries = list(await db.scalars(select(ImportEntry)))
                assert len(entries) == 1 and entries[0].state == "confirmed"
            # As after any automatic import: the queue shows it underway, nothing to claim.
            queue = await reviewer_client.get("/api/acquisition/reviews")
            assert queue.status_code == 200, queue.text
            [item] = queue.json()["items"]
            assert item["message"].startswith("Import underway") and not item["can_claim"]
            if not own:
                await reviewer_client.aclose()
        if handoff == "automatic-reassigned-review":
            # 0.9.3-test.9 (live, 2026-12-12): a hold whose review was reassigned fails
            # validate_inspection (409), and the per-build recheck raised it out of the
            # 10-second download scheduler on every run, so nothing was scheduled. The
            # recheck must skip that hold (left held, no notification), mark the build done
            # so it is not retried, and the scheduler must finish its pass.
            from sqlalchemy import text

            from app.db.models import DownloadHandoff
            from app.jobs.tasks import schedule_downloads

            async with database() as db, db.begin():
                auto = await db.scalar(select(AutomaticImport))
                handoff_row = await db.scalar(
                    select(DownloadHandoff).where(
                        DownloadHandoff.inspection_id == auto.inspection_id
                    )
                )
                handoff_row.active = False  # replaced by a newer review assignment
                held_message = auto.message
            build = "0.9.3-test.10"
            monkeypatch.setattr(get_settings(), "build_version", build)
            # The replay runs the same eligibility check, read-only, and names the reason.
            async with database() as db:
                await db.execute(text("SET TRANSACTION READ ONLY"))
                row = await db.scalar(select(AutomaticImport))
                skip = await automatic.build_recheck_skip(db, row)
                assert skip and "reassigned" in skip, skip
                await db.rollback()
            # The replay tool itself: the hold's line names the skip, and the replay passes.
            url = get_settings().database_url.get_secret_value()
            tool = replay_imports()
            results = await tool.replay(url)
            assert [item["recheck"] for item in results] == [f"skipped ({skip})"], results
            assert tool.report(results) is True
            # A recheck that fails is a replay failure before deploy (test.9 had none).

            async def broken(db, row):
                raise RuntimeError("recheck cannot handle this hold")

            real_skip = automatic.build_recheck_skip
            monkeypatch.setattr(automatic, "build_recheck_skip", broken)
            results = await tool.replay(url)
            assert results[0]["recheck"].startswith("error: RuntimeError"), results
            assert tool.report(results) is False
            monkeypatch.setattr(automatic, "build_recheck_skip", real_skip)
            async with database() as db, db.begin():
                events_before = await db.scalar(select(func.count(NotificationEvent.id)))
            await schedule_downloads(0)  # before the fix: HTTPException 409 out of here
            await schedule_downloads(1)  # marked done for this build: not rechecked again
            async with database() as db:
                auto = await db.scalar(select(AutomaticImport))
                assert auto.state == "held" and auto.message == held_message, auto.message
                assert auto.evidence["build_recheck"] == build
                assert "reassigned" in auto.evidence["build_recheck_skipped"]
                assert not any(key in auto.evidence for key in automatic.QUIET_KEYS)
                assert await db.scalar(select(func.count(NotificationEvent.id))) == events_before
            # Backstop: even a whole hold pass that raises cannot fail the scheduler, and the
            # passes after it still run.
            later = []

            async def failing_pass(db, limit=20):
                raise RuntimeError("closer broke")

            async def recorded_pass(db, limit=20):
                later.append(True)

            real_close, real_recheck = automatic.close_dead_holds, automatic.recheck_for_build
            monkeypatch.setattr(automatic, "close_dead_holds", failing_pass)
            monkeypatch.setattr(automatic, "recheck_for_build", recorded_pass)
            await schedule_downloads(2)
            await schedule_downloads(3)
            assert later == [True, True]
            monkeypatch.setattr(automatic, "close_dead_holds", real_close)
            monkeypatch.setattr(automatic, "recheck_for_build", real_recheck)
            # The manual Recheck still answers with the review's own 409, not a server error.
            response = await review_account[0].post(
                f"/api/organization/inspections/{auto.inspection_id}/retry"
            )
            assert response.status_code == 409, response.text
            assert "reassigned" in response.json()["detail"]
        if handoff == "automatic-one-time-retry":
            # 0.9.3 step 7: an import held before the deploy is rechecked once, by itself.
            # Make this hold look like one written by 0.9.2 (no hold_rules mark), correct
            # the catalog so the recheck can succeed, then run what the 10-second download
            # scheduler runs. No manual step.
            async with database() as db, db.begin():
                auto = await db.scalar(select(AutomaticImport))
                auto.evidence = {
                    key: value for key, value in auto.evidence.items() if key != "hold_rules"
                }
                (await db.get(Work, UUID(old["work_id"]))).authors = ["Other Writer"]
            async with database() as db, db.begin():
                await automatic.retry_held_once(db)
                await automatic.retry_held_once(db)  # once only: the mark stops a repeat
                auto = await db.scalar(select(AutomaticImport))
                assert auto.state == "inspecting", auto.message
                assert auto.evidence["one_time_retry"] == "0.9.3"
            await get_queue().run_worker_async(wait=False, concurrency=1)
            async with database() as db:
                auto = await db.scalar(select(AutomaticImport))
                assert auto.state == "importing", (auto.message, auto.evidence)
                entries = list(await db.scalars(select(ImportEntry)))
                assert len(entries) == 1 and entries[0].state == "confirmed"
        return
    if handoff in success:
        async with database() as db:
            auto = await db.scalar(select(AutomaticImport))
            assert auto.state == "importing", (auto.message, auto.evidence)
            plan = await db.get(
                FrozenImportPlan, (await db.get(ImportRun, auto.import_run_id)).plan_id
            )
            entries = list(await db.scalars(select(ImportEntry)))
            assert len(entries) == 1 and entries[0].state == "confirmed"
            if handoff == "automatic-pending-review":
                assert entries[0].version_id == created["version"]
                assert any(
                    "pending catalog metadata review does not block" in reason
                    for match in plan.document["matching_evidence"].values()
                    for candidate in match["candidates"]
                    for reason in candidate["reasons"]
                ), plan.document["matching_evidence"]
            if handoff == "automatic-pending-review-no-isbn":
                assert entries[0].version_id != created["version"]
                assert auto.evidence["linked_download"]["work_id"] == old["work_id"]
            if handoff in {
                "automatic-unmatched",
                "automatic-linked-audio",
                "automatic-numbered-audio",
                "automatic-selected-all-audio",
                "automatic-identified-missing-tags-audio",
                "automatic-subtitle-audio",
                "automatic-linked-ebook",
                "automatic-extra-author",
                "automatic-series-label",
                "automatic-variant-names",
                "automatic-untagged-name",
                "automatic-multiple-isbns",
                "automatic-multiple-isbns-unlisted",
                "automatic-pending-review-no-isbn",
            }:
                assert auto.evidence["linked_download"]["work_id"] == old["work_id"]
                if handoff in {"automatic-multiple-isbns", "automatic-multiple-isbns-unlisted"}:
                    imported_version = await db.get(Version, entries[0].version_id)
                    assert imported_version.work_id == UUID(old["work_id"])
                    assert imported_version.identifiers == {}
                    evidence = await db.scalar(
                        select(ProviderObject).where(
                            ProviderObject.version_id == imported_version.id,
                            ProviderObject.provider == "file-import",
                        )
                    )
                    assert len(evidence.snapshot["evidence"]["identifiers"]) == 2
                    assert not resolution_provider["calls"]
                if handoff == "automatic-linked-ebook":
                    imported_version = await db.get(Version, entries[0].version_id)
                    assert imported_version.work_id == UUID(old["work_id"])
                    assert imported_version.identifiers == {"isbn_13": "9781234567897"}
                    assert not resolution_provider["calls"]
            else:
                assert plan.document["matching_evidence"]
            fulfilled = await db.scalar(select(DownloadFulfillment))
            assert fulfilled and fulfilled.import_entry_id == entries[0].id
            assert (await db.scalar(select(DownloadIdentityClaim))).active
            if provider_mode:
                resolved = await db.get(Operation, UUID(auto.evidence["catalog_resolution"]))
                assert resolved.status == "completed" and resolved.owner_id == UUID(admin["id"])
                assert await db.scalar(
                    select(WorkMetadataSource.id).where(
                        WorkMetadataSource.work_id == UUID(old["work_id"])
                    )
                )
                assert all(
                    auth == ("Bearer requester-catalog-token" if path == "/v1/graphql" else None)
                    for path, auth in resolution_provider["calls"]
                )
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(AuditEvent)
                        .where(AuditEvent.action == "metadata.import.resolved")
                    )
                    == 1
                )
        assert qbit.calls.count("submit") == 1
        output = list(route["target"].rglob("*.mp3" if medium == "audio" else "*.epub"))
        if numbered_audio:
            assert len(output) == track_count
            assert {p.stat().st_ino for p in output} == {
                p.stat().st_ino for p in source.parent.glob("*.mp3")
            }
            assert {p.name: p.read_bytes() for p in source.parent.glob("*.mp3")} == contents
            assert [file["track"] for file in plan.document["groups"][0]["files"]] == list(
                range(1, track_count + 1)
            )
        else:
            assert len(output) == 1 and output[0].stat().st_ino == source.stat().st_ino
            assert output[0].read_bytes() == original == source.read_bytes()
        assert (neighbor / "unrelated.epub").exists()
        await automatic.run(auto.id)
        assert qbit.calls.count("submit") == 1
        activity = (await owner_client.get(f"/api/acquisition/downloads/{auto.attempt_id}")).json()
        assert activity["fulfillment"]["available_now"] and activity["inspection_id"] is None
        fulfilled_request = (
            await owner_client.get(f"/api/requests/{wanted['request']['id']}")
        ).json()
        assert not fulfilled_request["can_withdraw"]
        fulfilled_target = fulfilled_request["targets"][0]
        assert fulfilled_target["state"] == "satisfied"
        assert fulfilled_target["can_view_download_history"]
        assert not any(
            fulfilled_target[capability]
            for capability in ("can_recheck", "can_cancel", "can_repair", "needs_review")
        )
        if handoff.startswith("automatic-library-edited-copy"):
            await library_edited_copy(
                database, route, owner_client, wanted, monkeypatch, handoff.endswith("edition")
            )
        return
    if handoff:
        client = review_account[0]
        pending = (await client.get("/api/acquisition/reviews")).json()["items"][0]
        claimed = await client.post(
            f"/api/acquisition/reviews/{pending['attempt_id']}/claim",
            json={"revision": pending["revision"]},
            headers={"Idempotency-Key": "single-file-member-review"},
        )
        assert claimed.status_code == 202, claimed.text
        await get_queue().run_worker_async(wait=False, concurrency=1)
    async with database() as db:
        attempt = await db.scalar(select(DownloadAttempt))
        assert attempt.inspection_id
    inspected = (await client.get(f"/api/organization/inspections/{attempt.inspection_id}")).json()
    assert inspected["state"] == "ready", inspected
    assert inspected["snapshot"]["source_kind"] == "file"
    assert [file["path"] for file in inspected["snapshot"]["files"]] == [name]
    assert not (await client.get(f"/api/catalog/works/{old['work_id']}")).json()["availability"][
        "owned"
    ]
    settings = (await client.get("/api/organization/settings")).json()
    response = await client.post(
        f"/api/organization/inspections/{inspected['id']}/plans",
        json={
            "inspection_revision": inspected["snapshot"]["revision"],
            "profile_revision": settings["revision"],
            "selections": [
                {
                    "group_key": inspected["snapshot"]["groups"][0]["key"],
                    "work_id": old["work_id"],
                    "version_id": old["version_id"],
                    "full_content": True,
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    if handoff is True:
        async with database() as db, db.begin():
            selection = await db.get(AcquisitionSelection, UUID(selected_response.json()["id"]))
            frozen = selection.frozen
            selection.frozen = {
                **frozen,
                "requirements": {**frozen["requirements"], "version_id": str(uuid4())},
            }
        rejected = await client.post(
            f"/api/organization/inspections/{inspected['id']}/plans",
            json=json.loads(response.request.content),
        )
        assert rejected.status_code == 422, rejected.text
        async with database() as db, db.begin():
            (
                await db.get(AcquisitionSelection, UUID(selected_response.json()["id"]))
            ).frozen = frozen
    route["plan"], route["plan_id"] = response.json(), response.json()["id"]
    assert route["plan"]["document"]["source"]["source_kind"] == "file"
    # Prove a first-time route probe can use the selected file, not only a folder.
    if not handoff:
        await start_probe(client, route, key="file-scope-destination-probe")
        await get_queue().run_worker_async(wait=False, concurrency=1)
    destination = (await client.get("/api/organization/destinations")).json()[0]
    assert destination["probe"]["status"] == "verified", destination
    result = await start_import(client, route, key="file-scoped-import")
    assert result.status_code == 202, result.text
    if handoff:
        other, _ = await admin_client(database, "third-reviewer")
        async with aclosing(other):
            current_review = (await other.get("/api/acquisition/reviews")).json()["items"][0]
            denied = await other.post(
                f"/api/acquisition/reviews/{attempt.id}/claim",
                json={"revision": current_review["revision"]},
                headers={"Idempotency-Key": "cannot-reassign-reserved-import"},
            )
            assert denied.status_code == 409, denied.text
    if handoff in {"grant", "withdraw", "requester", "reviewer"}:
        loop = asyncio.get_running_loop()

        async def revoke():
            async with database() as db, db.begin():
                if handoff == "grant":
                    await db.execute(delete(LibraryGrant))
                elif handoff == "withdraw":
                    for reason in await db.scalars(select(AcquisitionReason)):
                        reason.active = False
                else:
                    identifier = UUID(admin["id"]) if handoff == "requester" else review_account[1]
                    (await db.get(User, identifier)).role = "viewer"

        def checkpoint(phase):
            if phase == "prepared":
                asyncio.run_coroutine_threadsafe(revoke(), loop).result(timeout=10)

        entry = result.json()["entries"][0]
        await execution.execute(UUID(entry["operation_id"]), checkpoint=checkpoint)
        async with database() as db:
            assert (await db.get(ImportEntry, UUID(entry["id"]))).state == "held"
            assert not await db.scalar(select(DownloadFulfillment.id))
        assert not list(route["target"].rglob("*.epub"))
        assert source.read_bytes() == original
        assert qbit.calls.count("submit") == 1
        return
    await get_queue().run_worker_async(wait=False, concurrency=1)
    imported = (await client.get(f"/api/organization/imports/{result.json()['id']}")).json()
    assert imported["entries"][0]["state"] == "confirmed", imported
    async with database() as db:
        fulfillment = await db.scalar(select(DownloadFulfillment))
        assert fulfillment and fulfillment.import_entry_id == UUID(imported["entries"][0]["id"])
        assert fulfillment.evidence["basis"] == "imported"
        selection = await db.get(AcquisitionSelection, UUID(selected_response.json()["id"]))
        assert selection.state == "fulfilled"
        assert (await db.get(AcquisitionReservation, selection.reservation_id)).state == "released"
        assert (await db.scalar(select(DownloadIdentityClaim))).active
    activity = (await owner_client.get(f"/api/acquisition/downloads/{attempt.id}")).json()
    assert activity["fulfillment"]["basis"] == "imported"
    assert activity["fulfillment"]["available_now"]
    output = list(route["target"].rglob("*.mp3" if medium == "audio" else "*.epub"))
    assert len(output) == 1 and output[0].stat().st_ino == source.stat().st_ino
    assert output[0].read_bytes() == source.read_bytes() == original
    assert (source.parent / "unrelated.epub").exists()
    assert (await client.get(f"/api/catalog/works/{old['work_id']}")).json()["availability"][
        "owned"
    ]
    repeated = await start_download(owner_client, selected_response.json())
    assert repeated.json()["id"] == started.json()["id"]
    assert qbit.calls.count("submit") == 1
    assert (await start_import(client, route, key="file-scoped-import-again")).json()["entries"][0][
        "state"
    ] == "skipped"


async def prepare_audio_route(client, database, route, work_id, source):
    catalog = await edition(database, work_id=UUID(work_id), medium="audio")
    async with database() as db, db.begin():
        (await db.get(Version, catalog["version"])).narrators = ["Jordan Lee"]
    inspected = await client.post(
        "/api/organization/inspections",
        headers={"Idempotency-Key": "audio-setup-inspection"},
        json={
            "source_key": "fixture",
            "relative_path": str(source.relative_to(route["source"])),
            "completed_download": True,
        },
    )
    assert inspected.status_code == 202, inspected.text
    await get_queue().run_worker_async(wait=False, concurrency=1)
    snapshot = (await client.get(f"/api/organization/inspections/{inspected.json()['id']}")).json()[
        "snapshot"
    ]
    profile = (await client.get("/api/organization/settings")).json()
    plan = await client.post(
        f"/api/organization/inspections/{inspected.json()['id']}/plans",
        json={
            "inspection_revision": snapshot["revision"],
            "profile_revision": profile["revision"],
            "selections": [
                {
                    "group_key": snapshot["groups"][0]["key"],
                    "work_id": work_id,
                    "version_id": str(catalog["version"]),
                    "full_content": True,
                }
            ],
        },
    )
    assert plan.status_code == 201, plan.text
    changed = await client.put(
        "/api/organization/destinations/ebooks",
        json={
            "library_id": route["library_id"],
            "medium": "audio",
            "backend_path": "/books",
            "expected_revision": route["destination"]["revision"],
        },
    )
    assert changed.status_code == 200, changed.text
    route["destination"], route["plan"], route["plan_id"] = (
        changed.json(),
        plan.json(),
        plan.json()["id"],
    )
    assert (await start_probe(client, route, key="audio-setup-probe")).status_code == 202
    await get_queue().run_worker_async(wait=False, concurrency=1)
    route["destination"] = (await client.get("/api/organization/destinations")).json()[0]
    assert route["destination"]["publication_available"]
    return catalog


async def library_edited_copy(database, route, owner_client, wanted, monkeypatch, other_edition):
    """T16-1 (2026-12-17; live: The Correspondent, Heaven's River, Morning Star,
    We Are Legion). The library edited a confirmed import's metadata; the scan marked the
    copy for review, the request went back to "wanted" and a second download of the same
    edition stopped at the import step behind the first. Now the confirmed import keeps
    the copy's match while its files are where BiblioHound put them; the held second import
    closes as already in the library; the request is satisfied."""
    import re

    from app.db.models import AssetContains, Library, LibraryAsset
    from app.domain import inventory
    from app.domain.download_fulfillment import reconcile_work
    from app.importing import entry_holds, imported_copies

    async with database() as db:
        entry = await db.scalar(select(ImportEntry).where(ImportEntry.state == "confirmed"))
        work_id = (await db.get(Version, entry.version_id)).work_id

    async def scan():
        route["scan_backend"].scan()
        async with database() as db, db.begin():
            asset = await db.get(LibraryAsset, entry.asset_id)
            library = await db.get(Library, asset.library_id)
            item = await route["scan_backend"].client().item(asset.external_id)
            await inventory.apply_item(
                db, library, item, library.generation, library.integration_id, {item.id}
            )
            await reconcile_work(db, work_id)
        async with database() as db:
            asset = await db.get(LibraryAsset, entry.asset_id)
            verified = list(
                await db.scalars(
                    select(AssetContains.verified).where(AssetContains.asset_id == asset.id)
                )
            )
            return asset.match_status, asset.full_content, verified

    async def target_state():
        found = (await owner_client.get(f"/api/requests/{wanted['request']['id']}")).json()
        return found["targets"][0]["state"]

    async def reservations():
        async with database() as db:
            return sorted(
                await db.scalars(
                    select(AcquisitionReservation.state)
                    .join(
                        AcquisitionTarget,
                        AcquisitionTarget.reservation_id == AcquisitionReservation.id,
                    )
                    .where(AcquisitionTarget.intent_id == UUID(wanted["request"]["id"]))
                )
            )

    async def close():
        async with database() as db, db.begin():
            auto = await db.scalar(select(AutomaticImport))
            auto.evidence = {k: v for k, v in auto.evidence.items() if k != "dead_hold_checked"}
        async with database() as db, db.begin():
            await automatic.close_dead_holds(db)
        async with database() as db:
            return await db.scalar(select(AutomaticImport))

    assert await scan() == ("matched", True, [True])
    # The library writes a publication year the import did not have.
    opf = next(route["target"].rglob("metadata.opf"))
    text = re.sub(r"<dc:date>[^<]*</dc:date>", "", opf.read_text())
    opf.write_text(text.replace("</dc:language>", "</dc:language><dc:date>1999</dc:date>", 1))
    real = imported_copies.still_imported

    async def before(*args):
        return set()

    monkeypatch.setattr(imported_copies, "still_imported", before)
    # Since T31 and T44 a changed year keeps the match; this replays what test.16 did before
    # that, so the decision is replaced here.
    decide = inventory.edition_decision

    def year_is_another_edition(*args):
        return "review", "its year changed"

    monkeypatch.setattr(inventory, "edition_decision", year_is_another_edition)
    # What test.16 did (live): the copy is held for review and the request is wanted again.
    assert await scan() == ("needs-review", False, [False])
    assert await target_state() == "wanted"
    assert await reservations() == ["planned"]
    # A second download of the book stopped at the import step behind the first.
    async with database() as db, db.begin():
        auto = await db.scalar(select(AutomaticImport))
        run = await db.get(ImportRun, entry.run_id)
        again = ImportRun(
            owner_id=run.owner_id,
            plan_id=run.plan_id,
            command_key=f"{run.command_key}-again",
            request=run.request,
        )
        db.add(again)
        version_id = entry.version_id
        if other_edition:
            # Heaven's River: the second download is another edition of the book.
            other = Version(work_id=work_id, medium="ebook", title="First Harbor", abridged=False)
            db.add(other)
            await db.flush()
            version_id = other.id
        await db.flush()
        held = ImportEntry(
            run_id=again.id,
            group_id=entry.group_id,
            version_id=version_id,
            destination_id=entry.destination_id,
            state="held",
            message="Another import already reserves this version; review that import first",
            reserved=False,
            specification=entry.specification,
            configuration=entry.configuration,
            expected_metadata=entry.expected_metadata,
        )
        db.add(held)
        await db.flush()
        auto.state, auto.import_run_id = "held", again.id
        auto.message = "Stopped at library: Another import already reserves this version"
        auto.evidence = {
            **{k: v for k, v in auto.evidence.items() if k != "finished"},
            "hold": entry_holds.entry_record(held),
            "entry_hold": str(held.id),
        }
    # The replay of this build says what happens to it, before deploy.
    wanted_section = {}
    results = await replay_imports().replay(
        get_settings().database_url.get_secret_value(), wanted=wanted_section
    )
    assert [item["after"] for item in results] == ["close"], results
    expected = (
        "Closed by this build after the next library scan: the requested book is in the library"
        if other_edition
        else "Closed by this build: Another import already put this edition in"
    )
    assert results[0]["reason"].startswith(expected), results
    copies = wanted_section["copies"]
    assert len(copies) == 2 and "keeps its match on the next library scan" in copies[0], copies
    assert copies[1].strip() == f"request {wanted['request']['id'][:8]} (ebook) is satisfied"
    closed = await close()
    if other_edition:
        # Another edition: only the request being satisfied closes it, not yet.
        assert closed.state == "held", closed.message
    else:
        assert closed.state == "importing" and closed.evidence["closed_dead_hold"] == (
            "already-in-library"
        ), (closed.message, closed.evidence)
        assert closed.message.startswith("Closed: Another import already put this edition in")
    # This build: the confirmed import keeps the copy's match.
    monkeypatch.setattr(imported_copies, "still_imported", real)
    assert await scan() == ("matched", True, [True])
    assert await target_state() == "satisfied"
    assert await reservations() == []  # released once the request is satisfied
    closed = await close()
    assert closed.state == "importing" and "finished" in closed.evidence, closed.message
    if other_edition:
        assert closed.evidence["closed_dead_hold"] == "in-library", closed.evidence
    async with database() as db:
        held = await db.get(ImportEntry, held.id)
        assert held.state == "skipped" and not held.reserved, held.message
    # Once it is the baseline, the library's metadata is not a change any more.
    monkeypatch.setattr(inventory, "edition_decision", decide)
    assert await scan() == ("matched", True, [True])
    if not other_edition:
        # Files moved or replaced: the confirmed import no longer vouches for the copy.
        monkeypatch.setattr(inventory, "edition_decision", year_is_another_edition)
        book = next(route["target"].rglob("*.epub"))
        book.rename(book.with_name("replaced.epub"))
        opf.write_text(opf.read_text().replace("1999", "2001"))
        assert (await scan())[0] == "needs-review"
