# ruff: noqa: F811
"""Item 10: each release goes to the client its protocol needs, chosen at download time.

A run is frozen with one primary client (here usually qBittorrent, no Usenet alternate:
runs started before SABnzbd was set up, recovery replacements). A Usenet release must
still reach today's Usenet client, a torrent release today's torrent client, and when
that client cannot take it the refusal names the exact check that failed.
"""

from uuid import UUID

import pytest
from sqlalchemy import select

from app.adapters.contracts import SubmissionReceipt
from app.config import get_settings
from app.db.models import AcquisitionSelection, Integration, Operation
from app.domain import automatic_routes, automatic_selection
from app.domain import download_attempts as downloads
from app.jobs.queue import get_queue
from app.jobs.retry import SourceSearchRetry
from app.security import encrypt_secrets
from tests.integration.test_acquisition import body, request
from tests.integration.test_import_destinations import route as destination_route  # noqa: F401
from tests.integration.test_import_execution import ready_route  # noqa: F401
from tests.integration.test_inspection_matching import edition
from tests.integration.test_prowlarr_sources import (
    configure,
    prowlarr_http,  # noqa: F401
    resolve,
    search,
)
from tests.nzb_fixture import nzb_bytes
from tests.prowlarr_fixture import release
from tests.torrent_fixture import torrent_bytes

pytestmark = pytest.mark.integration

DOWNLOAD = "https://prowlarr.test/base/7/download?apikey=secret-api&file=title&link="


class Accepting:
    """A client that takes any submission; the transfer itself is not under test."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def capabilities(self):
        pass

    async def submit(self, *args, **kwargs):
        return SubmissionReceipt(external_ids=["42"])

    async def find(self, **kwargs):
        return None


def usenet(title, name="nzb"):
    return release(
        guid=f"https://usenet.test/{name}",
        title=title,
        protocol="usenet",
        categories=[{"id": 7020}],
        downloadUrl=DOWNLOAD + name,
    )


def torrent(title, name="torrent"):
    return release(
        guid=f"https://tracker.test/{name}",
        title=title,
        protocol="torrent",
        categories=[{"id": 7020}],
        seeders=25,
        downloadUrl=DOWNLOAD + name,
    )


async def add_client(database, route, kind, name, **changes):
    config = {
        "save_path": "/downloads",
        "category": "books",
        "mappings": [
            {
                "download_root": "/downloads",
                "source_key": "fixture",
                "source_path": str(route["source"]),
            }
        ],
    }
    config.update(changes.pop("config", {}))
    async with database() as db, db.begin():
        row = Integration(
            kind=kind,
            name=name,
            base_url="http://client.test",
            encrypted_secrets=encrypt_secrets(
                {"api_key": "k"} if kind == "sabnzbd" else {"username": "u", "password": "p"}
            ),
            config=config,
            **{"credential_generation": 1, "status": "connected", **changes},
        )
        db.add(row)
        await db.flush()
        return str(row.id)


async def run_selection(
    client, database, route, prowlarr_http, monkeypatch, releases, primary, before_run=None
):
    """Search, then select automatically with ``primary`` frozen as the only client."""
    work_id = route["plan"]["document"]["groups"][0]["work_id"]
    await edition(database, work_id=UUID(work_id))
    await configure(client)
    prowlarr_http.update(
        releases=releases,
        bytes={
            "nzb": nzb_bytes(),
            "torrent": torrent_bytes(
                name=b"First Harbor", files=[{b"length": 12, b"path": [b"First Harbor.epub"]}]
            ),
            "nzb2": nzb_bytes(),
        },
    )
    # Resolve each release once up front (as test_usenet_imports does), so selection does
    # not wait on the source rate budget.
    for item in (await search(client)).json()["items"]:
        resolved = await resolve(client, item["id"])
        assert resolved.status_code == 200, resolved.text
    wanted = await request(
        client,
        body(
            {"work": work_id},
            "ebook",
            ebook_library_id=route["library_id"],
            download_constraints={"maximum_bytes": 1},
        ),
    )
    approved = await client.put(
        f"/api/organization/destinations/{route['destination']['id']}/automatic-import",
        json={
            "enabled": True,
            "expected_generation": 0,
            "destination_revision": route["destination"]["revision"],
        },
    )
    assert approved.status_code == 200 and approved.json()["ready"], approved.text
    for name in ("SabClient", "NzbClient", "QbitClient"):
        monkeypatch.setattr(downloads, name, Accepting)
    monkeypatch.setattr(get_settings(), "download_dispatch_enabled", True)
    searched = await client.post(
        f"/api/catalog/works/{work_id}/source-searches",
        json={"medium": "ebook"},
        headers={"Idempotency-Key": "item-10-search"},
    )
    assert searched.status_code == 202, searched.text
    await get_queue().run_worker_async(wait=False, concurrency=1)
    selected = await client.post(
        "/api/acquisition/automatic-selections",
        json={
            "intent_id": wanted["request"]["id"],
            "slot": "ebook",
            "search_id": searched.json()["id"],
            "downloader_id": primary,
            "downloader_generation": 1,
            "destination_id": route["destination"]["id"],
            "destination_revision": route["destination"]["revision"],
            "download_when_ready": True,
        },
        headers={"Idempotency-Key": "item-10-select"},
    )
    assert selected.status_code == 202, selected.text
    identifier = UUID(selected.json()["id"])
    if before_run is not None:
        await before_run(UUID(work_id))
    for _ in range(6):
        await get_queue().run_worker_async(wait=False, concurrency=1)
        async with database() as db:
            if (await db.get(Operation, identifier)).status in {"completed", "held", "failed"}:
                break
        try:
            await automatic_selection.run(identifier)
        except SourceSearchRetry:
            pass
    async with database() as db:
        operation = await db.get(Operation, identifier)
        selection = (
            await db.scalar(
                select(AcquisitionSelection).where(
                    AcquisitionSelection.id == UUID(operation.payload["selection_id"])
                )
            )
            if operation.payload.get("selection_id")
            else None
        )
        reasons = [
            reason
            for decision in operation.payload.get("decisions", [])
            for reason in decision.get("reasons", [])
        ]
        return operation, selection, reasons


# A range of release-name forms for the same book (tracker, Usenet scene, Calibre-ish).
NAMES = [
    "Alex Morgan - First Harbor [EPUB]",
    "First Harbor by Alex Morgan (epub)",
    "Alex.Morgan.First.Harbor.RETAIL.EPUB-BOOKS",
    "Morgan, Alex - First Harbor (retail) [epub]",
]


@pytest.mark.parametrize("name", NAMES)
async def test_usenet_release_reaches_todays_usenet_client_on_a_torrent_only_run(
    client, admin, database, ready_route, prowlarr_http, monkeypatch, name
):
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    sab = await add_client(database, ready_route, "sabnzbd", "Usenet")
    operation, selection, reasons = await run_selection(
        client, database, ready_route, prowlarr_http, monkeypatch, [usenet(name)], qbit
    )
    assert operation.status == "completed", (operation.message, reasons)
    assert "alternate_downloader_id" not in operation.payload["command"]
    assert str(selection.downloader_id) == sab


@pytest.mark.parametrize("name", NAMES)
async def test_torrent_release_reaches_todays_torrent_client_on_a_usenet_only_run(
    client, admin, database, ready_route, prowlarr_http, monkeypatch, name
):
    sab = await add_client(database, ready_route, "sabnzbd", "Usenet")
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    operation, selection, reasons = await run_selection(
        client, database, ready_route, prowlarr_http, monkeypatch, [torrent(name)], sab
    )
    assert operation.status == "completed", (operation.message, reasons)
    assert str(selection.downloader_id) == qbit


@pytest.mark.parametrize(
    ("down", "expected"),
    [
        ({"enabled": False}, 'SABnzbd "Usenet" is disabled. Enable it in Settings'),
        (
            {"status": "error", "last_error": "Connection refused"},
            'SABnzbd "Usenet" is not connected (status error: Connection refused)',
        ),
        (
            {"config": {"save_path": "/elsewhere"}},
            'SABnzbd "Usenet"\'s download folder (/elsewhere) is not mapped to an import source',
        ),
        (None, "No Usenet download client is set up"),
    ],
    ids=["disabled", "not-connected", "folder-not-mapped", "no-client"],
)
async def test_usenet_client_down_states_the_failed_check(
    client, admin, database, ready_route, prowlarr_http, monkeypatch, down, expected
):
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    if down is not None:
        await add_client(database, ready_route, "sabnzbd", "Usenet", **down)
    operation, selection, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [usenet("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "held" and selection is None
    assert any(reason.startswith(expected) for reason in reasons), reasons
    assert expected.split(".")[0] in operation.message, operation.message


async def test_two_usenet_clients_without_a_default_name_the_missing_choice(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    await add_client(database, ready_route, "sabnzbd", "Usenet")
    await add_client(database, ready_route, "nzbget", "Backup")
    operation, _, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [usenet("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "held"
    assert any(
        reason.startswith("No default Usenet download client is chosen and 2 Usenet clients")
        for reason in reasons
    ), reasons


async def test_library_folder_not_verified_for_the_usenet_client_is_named(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    await add_client(database, ready_route, "sabnzbd", "Usenet")

    async def unverified(*args):
        return None

    monkeypatch.setattr(automatic_routes, "verified_destination", unverified)
    operation, _, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [usenet("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "held"
    assert any(
        'is not verified for SABnzbd "Usenet"\'s download folder' in reason for reason in reasons
    ), reasons


@pytest.mark.parametrize(
    ("down", "expected"),
    [
        ({"enabled": False}, 'qBittorrent "Torrents" is disabled'),
        ({"status": "error"}, 'qBittorrent "Torrents" is not connected (status error)'),
    ],
    ids=["disabled", "not-connected"],
)
async def test_torrent_client_down_states_the_check_and_usenet_still_downloads(
    client, admin, database, ready_route, prowlarr_http, monkeypatch, down, expected
):
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    sab = await add_client(database, ready_route, "sabnzbd", "Usenet")
    async with database() as db, db.begin():
        row = await db.get(Integration, UUID(qbit))
        for field, value in down.items():
            setattr(row, field, value)
    # Torrent only: held with the exact check.
    operation, selection, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [torrent("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "held" and selection is None
    assert any(reason.startswith(expected) for reason in reasons), reasons
    assert sab


async def test_torrent_client_down_does_not_stop_a_usenet_release(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents", status="error")
    sab = await add_client(database, ready_route, "sabnzbd", "Usenet")
    operation, selection, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [
            torrent("Alex Morgan - First Harbor [EPUB]"),
            usenet("First Harbor by Alex Morgan (epub)"),
        ],
        qbit,
    )
    assert operation.status == "completed", (operation.message, reasons)
    assert str(selection.downloader_id) == sab
    assert all(
        reason.startswith('qBittorrent "Torrents" is not connected') for reason in reasons
    ), reasons


async def test_a_retested_client_is_still_used_after_its_revision_changed(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    """Editing a client bumps its revision; frozen runs use today's client, not a hold."""
    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    async with database() as db, db.begin():
        row = await db.get(Integration, UUID(qbit))
        row.credential_generation = 2
    operation, selection, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [torrent("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "completed", (operation.message, reasons)
    assert str(selection.downloader_id) == qbit


async def test_settings_show_each_release_types_readiness_or_the_failed_check(
    client, admin, database, ready_route, monkeypatch
):
    """Item 10: Settings name, per release type and library folder, what blocks downloads."""
    from app.db.models import User

    monkeypatch.setattr(get_settings(), "download_dispatch_enabled", True)
    await add_client(database, ready_route, "qbittorrent", "Torrents")
    sab = await add_client(database, ready_route, "sabnzbd", "Usenet", enabled=False)

    async def readiness():
        response = await client.get("/api/acquisition/selections/options")
        assert response.status_code == 200, response.text
        return {item["protocol"]: item for item in response.json()["protocols"]}

    # No folder is approved for automatic imports yet: each folder names that check.
    found = await readiness()
    assert found["nzb"] == {
        "protocol": "nzb",
        "client_id": None,
        "client_name": None,
        "ready": False,
        "reason": 'SABnzbd "Usenet" is disabled. Enable it in Settings → Download clients.',
        "folders": [],
    }
    assert found["torrent"]["client_name"] == 'qBittorrent "Torrents"'
    assert not found["torrent"]["ready"]
    assert (
        "An administrator must approve automatic imports"
        in (found["torrent"]["folders"][0]["reason"])
    )
    approved = await client.put(
        f"/api/organization/destinations/{ready_route['destination']['id']}/automatic-import",
        json={
            "enabled": True,
            "expected_generation": 0,
            "destination_revision": ready_route["destination"]["revision"],
        },
    )
    assert approved.status_code == 200, approved.text
    async with database() as db, db.begin():
        (await db.get(Integration, UUID(sab))).enabled = True
    found = await readiness()
    assert found["torrent"]["ready"] and found["nzb"]["ready"], found
    assert found["nzb"]["client_name"] == 'SABnzbd "Usenet"'
    assert [folder["ready"] for folder in found["nzb"]["folders"]] == [True]
    # Members never see client errors.
    async with database() as db, db.begin():
        (await db.get(User, UUID(admin["id"]))).role = "member"
    response = await client.get("/api/acquisition/selections/options")
    assert response.status_code == 200 and response.json()["protocols"] == []


async def test_replay_shows_what_this_build_does_for_releases_refused_for_no_route(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    """Testing rule B: the pre-deploy replay predicts item 10 for live held selections."""
    from tests.integration.test_single_file_acquisition import replay_imports

    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    sab = await add_client(database, ready_route, "sabnzbd", "Usenet", enabled=False)
    operation, _, _ = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [usenet("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "held"
    # As the previous build recorded it, then SABnzbd is fixed in Settings.
    async with database() as db, db.begin():
        row = await db.get(Operation, operation.id)
        row.payload = {
            **row.payload,
            "decisions": [
                {**item, "reasons": ["No ready Usenet download route. Check SABnzbd ..."]}
                for item in row.payload["decisions"]
            ],
        }
        (await db.get(Integration, UUID(sab))).enabled = True
    wanted = {}
    await replay_imports().replay(get_settings().database_url.get_secret_value(), wanted=wanted)
    lines = wanted["routes"]
    assert any(line.startswith('Usenet releases: ready, SABnzbd "Usenet"') for line in lines), lines
    assert any(
        "1 nzb release(s) refused for no client route" in line
        and line.endswith('if searched again, this build sends them to SABnzbd "Usenet"')
        for line in lines
    ), lines


async def test_a_book_whose_requests_are_all_satisfied_is_never_downloaded(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    """Heaven's River: the library gets the book while a selection waits.

    Whatever client would take the release, a satisfied request downloads nothing.
    """
    from app.db.models import AssetContains, DownloadAttempt, LibraryAsset, Version
    from app.domain.acquisition import reconcile_requests

    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")

    async def library_gets_the_book(work_id):
        async with database() as db, db.begin():
            version = await db.scalar(select(Version).where(Version.work_id == work_id))
            asset = LibraryAsset(
                library_id=UUID(ready_route["library_id"]),
                external_id="already-there",
                version_id=version.id,
                medium="ebook",
                state="present",
                full_content=True,
            )
            db.add(asset)
            await db.flush()
            db.add(AssetContains(asset_id=asset.id, work_id=work_id, verified=True))
        await reconcile_requests()

    operation, selection, reasons = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [torrent("Alex Morgan - First Harbor [EPUB]")],
        qbit,
        before_run=library_gets_the_book,
    )
    assert selection is None, operation.message
    assert operation.message.startswith("Requested media is already available")
    async with database() as db:
        assert (await db.scalar(select(DownloadAttempt))) is None


async def test_replay_says_a_satisfied_request_downloads_nothing(
    client, admin, database, ready_route, prowlarr_http, monkeypatch
):
    """Heaven's River: refused releases of a request the library now satisfies."""
    from app.db.models import AssetContains, LibraryAsset, Version
    from app.domain.acquisition import reconcile_requests
    from tests.integration.test_single_file_acquisition import replay_imports

    qbit = await add_client(database, ready_route, "qbittorrent", "Torrents")
    operation, _, _ = await run_selection(
        client,
        database,
        ready_route,
        prowlarr_http,
        monkeypatch,
        [usenet("Alex Morgan - First Harbor [EPUB]")],
        qbit,
    )
    assert operation.status == "held"
    async with database() as db, db.begin():
        row = await db.get(Operation, operation.id)
        row.payload = {
            **row.payload,
            "decisions": [
                {**item, "reasons": ["No ready Usenet download route. Check SABnzbd ..."]}
                for item in row.payload["decisions"]
            ],
        }
        work_id = UUID(ready_route["plan"]["document"]["groups"][0]["work_id"])
        version = await db.scalar(select(Version).where(Version.work_id == work_id))
        asset = LibraryAsset(
            library_id=UUID(ready_route["library_id"]),
            external_id="already-there",
            version_id=version.id,
            medium="ebook",
            state="present",
            full_content=True,
        )
        db.add(asset)
        await db.flush()
        db.add(AssetContains(asset_id=asset.id, work_id=version.work_id, verified=True))
    await reconcile_requests()
    wanted = {}
    await replay_imports().replay(get_settings().database_url.get_secret_value(), wanted=wanted)
    assert any(
        "1 nzb release(s) refused for no client route" in line
        and line.endswith("request satisfied: this build downloads nothing")
        for line in wanted["routes"]
    ), wanted["routes"]


async def test_a_folder_with_automatic_imports_turned_off_names_that_check(
    client, admin, database, ready_route, monkeypatch
):
    """T19-1 (Grimmory Bookdrop): not the catch-all 'approval changed; review this import'."""
    from tests.integration.test_single_file_acquisition import replay_imports

    monkeypatch.setattr(get_settings(), "download_dispatch_enabled", True)
    await add_client(database, ready_route, "qbittorrent", "Torrents")
    endpoint = f"/api/organization/destinations/{ready_route['destination']['id']}"
    approved = await client.put(
        endpoint + "/automatic-import",
        json={
            "enabled": True,
            "expected_generation": 0,
            "destination_revision": ready_route["destination"]["revision"],
        },
    )
    assert approved.status_code == 200, approved.text
    turned_off = await client.put(
        endpoint + "/automatic-import",
        json={
            "enabled": False,
            "expected_generation": approved.json()["generation"],
            "destination_revision": ready_route["destination"]["revision"],
        },
    )
    assert turned_off.status_code == 200, turned_off.text
    response = await client.get("/api/acquisition/selections/options")
    (torrent_status,) = [
        item for item in response.json()["protocols"] if item["protocol"] == "torrent"
    ]
    (folder,) = torrent_status["folders"]
    assert "Automatic imports are turned off for this library folder" in folder["reason"]
    assert "approval changed" not in folder["reason"]
    wanted = {}
    await replay_imports().replay(get_settings().database_url.get_secret_value(), wanted=wanted)
    assert any(line.endswith(": nothing routes here") for line in wanted["routes"]), wanted
    assert any("Automatic imports are turned off" in line for line in wanted["routes"]), wanted
