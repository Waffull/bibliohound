"""Fork item 4 (D8): waiting requests are searched again, always on the same request."""

# ruff: noqa: F401, F811
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.db.models import (
    AcquisitionIntent,
    AcquisitionReason,
    AcquisitionTarget,
    AuditEvent,
    DownloadAttempt,
    ListAcquisitionBook,
    ListAcquisitionPolicy,
    MonitoredRelease,
    NotificationEvent,
    Operation,
    SourceResult,
    User,
    Work,
    WorkMetadataSource,
)
from app.domain import automatic_selection, quick_add, wanted_research
from app.domain.wanted_research import RESEARCHED, run_once
from tests.integration.test_acquisition import body, catalog, request
from tests.integration.test_acquisition_selections import selection_route
from tests.integration.test_automatic_dispatch import authorized
from tests.integration.test_automatic_selection import source
from tests.integration.test_quick_add import complete_search, defaults
from tests.integration.test_request_approvals import session_for

pytestmark = pytest.mark.integration


@pytest.fixture
async def research_on(database, catalog, monkeypatch, request):
    monkeypatch.setattr(get_settings(), "wanted_research_hours", 20)
    monkeypatch.setattr(get_settings(), "wanted_research_batch", 10)
    if "authorized" in request.fixturenames:
        request.getfixturevalue("authorized")
    # The shared fixtures leave a request of their own; these tests count only theirs.
    async with database() as db, db.begin():
        for reason in await db.scalars(select(AcquisitionReason)):
            reason.active = False


async def saved(client, work_id, mode="audio"):
    """'Save to wanted': a request nobody has searched for yet."""
    result = await request(client, {"work_id": str(work_id), "specification": {"mode": mode}})
    return UUID(result["request"]["id"])


async def research_operations(database, intent_id=None):
    async with database() as db:
        rows = await db.scalars(
            select(Operation)
            .where(Operation.kind == quick_add.KIND, Operation.payload["research"].astext == "true")
            .order_by(Operation.created_at)
        )
        return [
            row for row in rows if intent_id is None or row.payload["intent_id"] == str(intent_id)
        ]


async def counts(database):
    async with database() as db:
        return (
            await db.scalar(select(func.count()).select_from(AcquisitionIntent)),
            await db.scalar(select(func.count()).select_from(AcquisitionReason)),
        )


async def finish(database, operation_id, status="held", message="No releases were found"):
    async with database() as db, db.begin():
        operation = await db.get(Operation, operation_id)
        operation.status, operation.message = status, message


async def another_work(database, title):
    async with database() as db, db.begin():
        work = Work(title=title, authors=["Writer"])
        db.add(work)
        await db.flush()
        db.add(
            WorkMetadataSource(
                work_id=work.id,
                provider="hardcover",
                external_id=f"fixture-{title}",
                fetched_at=datetime.now(UTC),
                snapshot={
                    "provider": "hardcover",
                    "external_id": f"fixture-{title}",
                    "title": title,
                },
            )
        )
        return work.id


async def test_a_saved_request_is_searched_again_on_the_same_request_and_downloads(
    client, database, authorized, catalog, research_on
):
    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    intent_id = await saved(client, catalog["work"])
    before = await counts(database)

    assert await run_once() == [intent_id]

    [operation] = await research_operations(database, intent_id)
    assert operation.payload.get("search_id"), operation.payload
    assert await counts(database) == before
    async with database() as db:
        search = await db.get(Operation, UUID(operation.payload["search_id"]))
        assert search.payload["command"]["request_id"] == str(intent_id)
        audit = await db.scalar(
            select(AuditEvent).where(
                AuditEvent.entity_id == intent_id, AuditEvent.action == RESEARCHED
            )
        )
        assert audit.action == RESEARCHED and audit.detail["last_searched"] is None
    await complete_search(database, operation.id, authorized)
    await quick_add.run(operation.id)
    async with database() as db:
        parent = await db.get(Operation, operation.id)
        child = UUID(parent.payload["slots"]["audio"]["operation_id"])
    await automatic_selection.run(child)
    await quick_add.run(operation.id)
    await quick_add.run(operation.id)
    async with database() as db:
        done = await db.get(Operation, operation.id)
        assert done.status == "completed", done.message
        assert await db.scalar(select(func.count()).select_from(DownloadAttempt)) == 1
    assert await counts(database) == before
    # The request is downloading, so the next run leaves it alone.
    assert await run_once(datetime.now(UTC) + timedelta(hours=21)) == []


async def test_changed_defaults_never_create_a_second_request(
    client, database, authorized, catalog, research_on
):
    """The same request is searched again even after a settings change."""
    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    intent_id = await saved(client, catalog["work"])
    before = await counts(database)
    now = datetime.now(UTC)
    assert await run_once(now) == [intent_id]
    [first] = await research_operations(database, intent_id)
    await finish(database, first.id)
    # Searched less than 20 hours ago: not again.
    assert await run_once(now + timedelta(hours=1)) == []

    await defaults(client, authorized, audio_formats=["flac"])
    assert await run_once(now + timedelta(hours=21)) == [intent_id]
    operations = await research_operations(database, intent_id)
    assert len(operations) == 2
    assert await counts(database) == before
    async with database() as db:
        intent = await db.get(AcquisitionIntent, intent_id)
        # The search keeps the request's own frozen policy.
        assert intent.release_policy["preferences"]["audio_formats"] == ["m4b", "mp3"]
        # A held re-search notifies nobody.
        event = await db.scalar(
            select(NotificationEvent).where(
                NotificationEvent.key == f"operations:{first.id}:operation.held"
            )
        )
        assert event is not None and event.routed_at is not None


@pytest.mark.parametrize("off", ["hours", "recovery", "dispatch"])
async def test_nothing_runs_when_turned_off(
    client, database, authorized, catalog, research_on, monkeypatch, off
):
    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    await saved(client, catalog["work"])
    if off == "hours":
        monkeypatch.setattr(get_settings(), "wanted_research_hours", 0)
    elif off == "recovery":
        monkeypatch.setattr(get_settings(), "recovery_mode", True)
    else:
        monkeypatch.setattr(get_settings(), "download_dispatch_enabled", False)
    assert await run_once() == []
    assert await research_operations(database) == []


@pytest.mark.parametrize("owner", ["monitor", "list", "searching", "inactive"])
async def test_requests_searched_elsewhere_are_skipped(
    client, database, authorized, catalog, research_on, owner
):
    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    intent_id = await saved(client, catalog["work"])
    async with database() as db, db.begin():
        intent = await db.get(AcquisitionIntent, intent_id)
        if owner == "monitor":
            db.add(
                MonitoredRelease(
                    owner_id=intent.owner_id,
                    work_id=intent.work_id,
                    state="wanted",
                    next_check_at=datetime.now(UTC) + timedelta(hours=6),
                )
            )
        elif owner == "list":
            policy = ListAcquisitionPolicy(
                owner_id=intent.owner_id,
                configuration={},
                baseline_at=datetime.now(UTC),
                next_check_at=datetime.now(UTC) + timedelta(hours=6),
                message="Watching",
            )
            db.add(policy)
            await db.flush()
            db.add(
                ListAcquisitionBook(
                    policy_id=policy.id,
                    work_id=intent.work_id,
                    generation=policy.generation,
                    state="requested",
                    message="Requested",
                    intent_id=intent.id,
                )
            )
        elif owner == "searching":
            db.add(
                Operation(
                    owner_id=intent.owner_id,
                    kind=quick_add.KIND,
                    idempotency_key=f"running-{uuid4()}",
                    status="running",
                    payload={"intent_id": str(intent.id)},
                    message="Searching",
                )
            )
        else:
            (await db.get(User, intent.owner_id)).active = False
    assert await run_once() == []


async def test_pending_approval_is_not_searched(client, admin, database, catalog, research_on):
    created = await client.post(
        "/api/auth/users",
        json={
            "username": "waiting",
            "display_name": "Waiting Reader",
            "password": "a long waiting password",
            "role": "requester",
        },
    )
    assert created.status_code == 201, created.text
    reader = await session_for("waiting", "a long waiting password")
    try:
        result = await request(reader, body(catalog, "audio"))
        assert result["request"]["approval_status"] == "pending"
    finally:
        await reader.aclose()
    assert await run_once() == []


async def member_owner(client, database, authorized):
    """The fixture's account, with its download settings, made a plain Requester (no
    auto-download), and a second administrator who approves its requests."""
    from app.db.models import ImportDestination, LibraryGrant
    from app.domain.permissions import REQUESTER

    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    created = await client.post(
        "/api/auth/users",
        json={
            "username": "approver",
            "display_name": "Approver",
            "password": "a long approver password",
            "role": "admin",
        },
    )
    assert created.status_code == 201, created.text
    async with database() as db, db.begin():
        owner = await db.scalar(select(User).where(User.username != "approver"))
        destination = await db.get(ImportDestination, UUID(authorized["body"]["destination_id"]))
        owner.role, owner.permissions = "member", REQUESTER
        db.add(LibraryGrant(user_id=owner.id, library_id=destination.library_id))
        owner_id = owner.id
        # The automatic import route stays approved by an administrator.
        from app.db.models import AutomaticImportPolicy

        policy = await db.scalar(select(AutomaticImportPolicy))
        policy.approved_by = await db.scalar(select(User.id).where(User.username == "approver"))
    return owner_id, await session_for("approver", "a long approver password")


async def drive(database, authorized, operation_id):
    """Run the owner's search to a download (the background jobs, in order)."""
    await complete_search(database, operation_id, authorized)
    async with database() as db, db.begin():
        parent = await db.get(Operation, operation_id)
        search = await db.get(Operation, UUID(parent.payload["search_id"]))
        from app.db.models import SourceResult

        for row in await db.scalars(
            select(SourceResult).where(SourceResult.operation_id == search.id)
        ):
            row.owner_id = parent.owner_id  # the owner's own search results
    await quick_add.run(operation_id)
    async with database() as db:
        parent = await db.get(Operation, operation_id)
        child = UUID(parent.payload["slots"]["audio"]["operation_id"])
    await automatic_selection.run(child)
    await quick_add.run(operation_id)
    await quick_add.run(operation_id)


async def test_a_members_approved_request_downloads_as_its_owner_with_no_admin_action(
    client, database, authorized, catalog, research_on
):
    """D8 option 2 (2026-12-14; live: "James" stuck at "Approved. An account that
    can download will add it to the library."). Approving is the only admin action: the
    request then searches and downloads by itself, as its owner, on its own request."""
    owner_id, approver = await member_owner(client, database, authorized)
    try:
        pending = (await request(client, body(catalog, "audio")))["request"]
        assert pending["approval_status"] == "pending"
        before = await counts(database)
        approved = await approver.post(
            f"/api/requests/{pending['id']}/decision",
            json={"status": "approved", "expected_status": "pending"},
            headers={"Idempotency-Key": "approve-member-request"},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["download_started"] is True, approved.json()
        view = approved.json()["request"]
        assert view["can_start_download"] is False  # nothing left for the admin to do
        assert "An account that can download" not in str(view)
    finally:
        await approver.aclose()
    [operation] = await research_operations(database, pending["id"])
    assert operation.owner_id == owner_id and operation.payload["approved_request"] is True
    await drive(database, authorized, operation.id)
    async with database() as db:
        done = await db.get(Operation, operation.id)
        assert done.status == "completed", done.message
        attempt = await db.scalar(select(DownloadAttempt))
        assert attempt is not None and attempt.owner_id == owner_id
        # Never a second request, never one owned by the approver.
        intents = list(await db.scalars(select(AcquisitionIntent)))
        assert [row.owner_id for row in intents if row.id == UUID(pending["id"])] == [owner_id]
        assert not await db.scalar(
            select(Operation.id).where(
                Operation.kind == quick_add.KIND, Operation.owner_id != owner_id
            )
        )
    assert await counts(database) == before
    # The owner's own view says it is downloading, not waiting for anyone.
    view = (await client.get(f"/api/requests/{pending['id']}")).json()
    assert "An account that can download" not in str(view), view


async def test_the_research_downloads_an_approved_members_request_too(
    client, database, authorized, catalog, research_on
):
    """D8 option 2 in the hourly re-search: an approved request whose first search found
    nothing is searched again as its owner, and downloads."""
    owner_id, approver = await member_owner(client, database, authorized)
    try:
        pending = (await request(client, body(catalog, "audio")))["request"]
        approved = await approver.post(
            f"/api/requests/{pending['id']}/decision",
            json={"status": "approved", "expected_status": "pending"},
            headers={"Idempotency-Key": "approve-member-request"},
        )
        assert approved.status_code == 200, approved.text
    finally:
        await approver.aclose()
    [first] = await research_operations(database, pending["id"])
    await finish(database, first.id)  # the first search found nothing
    now = datetime.now(UTC) + timedelta(hours=21)
    assert await run_once(now) == [UUID(pending["id"])]
    second = (await research_operations(database, pending["id"]))[-1]
    assert second.id != first.id and second.owner_id == owner_id
    await drive(database, authorized, second.id)
    async with database() as db:
        attempt = await db.scalar(select(DownloadAttempt))
        assert attempt is not None and attempt.owner_id == owner_id


@pytest.mark.parametrize("change", ["withdrawn", "declined", "never-approved"])
async def test_an_owner_without_auto_download_needs_a_standing_approval(
    client, database, authorized, catalog, research_on, change
):
    """Without a current approval from someone else, nothing downloads for this owner."""
    from app.domain.permissions import approved_request, request_approved

    owner_id, approver = await member_owner(client, database, authorized)
    try:
        pending = (await request(client, body(catalog, "audio")))["request"]
        if change != "never-approved":
            approved = await approver.post(
                f"/api/requests/{pending['id']}/decision",
                json={"status": "approved", "expected_status": "pending"},
                headers={"Idempotency-Key": "approve-member-request"},
            )
            assert approved.status_code == 200, approved.text
    finally:
        await approver.aclose()
    async with database() as db, db.begin():
        intent = await db.get(AcquisitionIntent, UUID(pending["id"]))
        for reason in await db.scalars(
            select(AcquisitionReason).where(AcquisitionReason.intent_id == intent.id)
        ):
            if change == "withdrawn":
                reason.active = False
            elif change == "declined":
                reason.approval_status = "declined"
        assert not await request_approved(db, intent)
    assert approved_request.get() is False  # nothing leaks out of a request
    operations = await research_operations(database, pending["id"])
    for operation in operations:
        # A search started at approval stops at its next step once the approval is gone.
        await complete_search(database, operation.id, authorized)
        await quick_add.run(operation.id)
        async with database() as db:
            stopped = await db.get(Operation, operation.id)
            assert stopped.status == "held", stopped.message
    assert await run_once(datetime.now(UTC) + timedelta(hours=21)) == []
    async with database() as db:
        assert not await db.scalar(select(DownloadAttempt.id))


async def test_the_cap_takes_the_oldest_requests_first(
    client, database, authorized, catalog, research_on, monkeypatch
):
    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    monkeypatch.setattr(get_settings(), "wanted_research_batch", 2)
    works = [catalog["work"], await another_work(database, "Lighthouse")]
    works.append(await another_work(database, "Breakwater"))
    intents = [await saved(client, work) for work in works]
    async with database() as db, db.begin():
        for age, intent_id in zip((1, 3, 2), intents, strict=True):
            (await db.get(AcquisitionIntent, intent_id)).created_at = datetime.now(UTC) - timedelta(
                days=age
            )
    now = datetime.now(UTC)
    first = await run_once(now)
    assert first == [intents[1], intents[2]]
    # Same window again: the two are searching, so only the third is left.
    assert await run_once(now) == [intents[0]]
    assert await run_once(now) == []
    assert len(await research_operations(database)) == 3


def replay_tool():
    import importlib.util
    import sys
    from pathlib import Path

    tools = Path(__file__).resolve().parents[2] / "fork" / "tools"
    sys.path.insert(0, str(tools))
    spec = importlib.util.spec_from_file_location(
        "replay_imports_wanted", tools / "replay_imports.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_replay_lists_due_requests_and_upstream_duplicates(
    client, database, authorized, catalog, research_on, capsys
):
    """The replay shows, read-only, what the job would search and the F-1 duplicates."""
    from tests.integration.test_quick_add import add

    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    first = await add(client, catalog["work"], "audio")
    assert first.status_code == 202, first.text
    await finish(database, UUID(first.json()["id"]))
    # Upstream quick add after a change of defaults: a second request.
    await defaults(client, authorized, audio_formats=["flac"])
    second = await add(client, catalog["work"], "audio")
    assert second.status_code == 202, second.text
    async with database() as db:
        ids = [
            (await db.get(Operation, UUID(response.json()["id"]))).payload["intent_id"]
            for response in (first, second)
        ]
    assert ids[0] != ids[1]
    saved_id = await saved(client, await another_work(database, "Lighthouse"))

    tool = replay_tool()
    async with database() as db:
        section = await tool.wanted_section(db)
        await db.rollback()
    assert "error" not in section, section
    due = {row["request"]: row for row in section["preview"]["due"]}
    assert due[str(saved_id)]["action"] == "search"
    assert due[str(saved_id)]["last_searched"] is None
    # The first quick add was searched just now, the second is still searching.
    assert ids[0] not in due and ids[1] not in due
    assert section["preview"]["elsewhere"]["search running"] == 1
    [group] = section["duplicates"]
    assert [entry["request"] for entry in group["requests"]] == ids
    assert [entry["proposal"] for entry in group["requests"]] == ["keep", "leave (busy)"]
    assert tool.report_wanted(section) is True
    printed = capsys.readouterr().out
    assert "Duplicate requests (OPEN-ITEMS F-1): 1 book(s)" in printed
    assert f"{saved_id}  'Lighthouse'" in printed
    # Nothing was written: no re-search started, no audit row.
    assert await research_operations(database) == []


async def test_a_waiting_request_says_it_is_searched_automatically_with_its_dates(
    client, database, authorized, catalog, research_on
):
    """T19-2 (D8): no waiting request invites a release pick; it says when it is searched."""
    from app.db.models import AcquisitionTarget
    from app.domain.acquisition import WANTED_MESSAGE

    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    intent_id = await saved(client, catalog["work"])
    async with database() as db:
        stored = await db.scalar(
            select(AcquisitionTarget.message).where(AcquisitionTarget.intent_id == intent_id)
        )
    assert stored == WANTED_MESSAGE and "choose" not in stored.lower()
    shown = (await client.get(f"/api/requests/{intent_id}")).json()["targets"][0]["message"]
    assert shown == (
        "Wanted; it is searched for and downloaded automatically. "
        "Not searched yet. It is searched at the next hourly run."
    )
    assert await run_once() == [intent_id]
    shown = (await client.get(f"/api/requests/{intent_id}")).json()["targets"][0]
    assert "choose" not in shown["message"].lower()
    from app.api.requests import search_dates

    async with database() as db:
        dates = await search_dates(db, intent_id)
    from app.domain.display_time import shown as local
    from app.domain.wanted_research import last_searched

    async with database() as db:
        last = (await last_searched(db, [intent_id]))[intent_id]
    # T22: dates and times, in the display time zone (EST/EDT).
    assert dates == (
        f"Last searched {local(last)}. Next automatic search: within an hour after "
        f"{local(last + timedelta(hours=20))}."
    )


async def test_the_waiting_list_prints_what_members_see_not_the_stored_text(
    client, database, research_on
):
    """T20-1 (2026-12-18): live rows still store "Saved to wanted; choose a source
    release to continue" from older builds; the request page never shows it."""
    from app.domain.request_overview import waiting_requests

    intent_id = await saved(client, await another_work(database, "Lighthouse"))
    async with database() as db, db.begin():
        for target in await db.scalars(
            select(AcquisitionTarget).where(AcquisitionTarget.intent_id == intent_id)
        ):
            target.message = "Saved to wanted; choose a source release to continue"
    async with database() as db:
        (row,) = [row for row in await waiting_requests(db) if row["request"] == str(intent_id)]
        await db.rollback()
    assert row["message"].startswith("Saved to wanted")
    assert row["shown"].startswith("Wanted; it is searched for and downloaded automatically.")
    assert "choose" not in row["shown"]
    page = await client.get(f"/api/requests/{intent_id}")
    assert page.status_code == 200, page.text
    assert [t["message"] for t in page.json()["targets"]] == [row["shown"]]


async def test_members_see_waiting_text_when_no_release_qualified(client, database, research_on):
    """T21-1 (2026-12-18): a search that found releases but none qualified showed
    members every rejected release name ("No release qualified for automatic download: …").
    Members see that it waits and when it is searched again (D8); an administrator keeps
    the rejected releases."""
    from app.api.requests import view
    from app.db.models import User

    intent_id = await saved(client, await another_work(database, "Lighthouse"))
    async with database() as db, db.begin():
        intent = await db.get(AcquisitionIntent, intent_id)
        slot = (
            await db.scalars(
                select(AcquisitionTarget.slot).where(AcquisitionTarget.intent_id == intent_id)
            )
        ).first()
        operation = Operation(
            owner_id=intent.owner_id,
            kind="acquisition.auto-select",
            idempotency_key=f"t21-{uuid4()}",
            status="held",
            message=(
                "No release qualified for automatic download: Other Author - Harbor Lights 2 "
                "(epub) (The source must corroborate the catalog title and author)"
            ),
        )
        operation.payload = {
            "command": {"intent_id": str(intent_id), "slot": slot},
            "decisions": [
                {
                    "result_id": str(uuid4()),
                    "reasons": ["The source must corroborate the catalog title and author"],
                }
            ],
        }
        db.add(operation)
    async with database() as db:
        intent = await db.get(AcquisitionIntent, intent_id)
        owner = await db.get(User, intent.owner_id)
        admin_view = await view(db, owner, intent)
        assert "Harbor Lights 2" not in admin_view.targets[0].message
        owner.role = "member"
        member_view = await view(db, owner, intent)
        await db.rollback()
    message = member_view.targets[0].message
    assert "Harbor Lights 2" not in message and "No release qualified" not in message
    # T36: members get one plain sentence; the per-reason detail is the admins'.
    assert message.startswith("1 release was found, but it is not this "), message
    assert "searched again" in message
    # T37: administrators get the same one sentence; the
    # per-release detail is in the folded Details part.
    assert admin_view.targets[0].message == message
    details = admin_view.targets[0].details or ""
    assert "not clearly this book" in details and "Last searched" in details, details


async def test_search_now_searches_a_waiting_request_and_restarts_the_schedule(
    client, database, authorized, catalog, research_on
):
    """T22 (2026-12-18): "Search now" for the owner or an administrator. It searches
    like the hourly job (as the owner, same request), counts as the last search, and is
    refused with the reason when the request is not waiting or was just searched."""
    from app.domain.wanted_research import MANUAL_COOLDOWN, last_searched

    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    intent_id = await saved(client, await another_work(database, "Lighthouse"))
    view = (await client.get(f"/api/requests/{intent_id}")).json()
    assert view["can_search_now"] is True
    response = await client.post(f"/api/requests/{intent_id}/search")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["message"].startswith("Searching now.")
    assert body["request"]["can_search_now"] is False  # its search is running
    operations = await research_operations(database, intent_id)
    assert [str(row.id) for row in operations] == [body["operation_id"]]
    async with database() as db:
        audit = await db.scalar(
            select(AuditEvent).where(
                AuditEvent.entity_id == intent_id, AuditEvent.action == RESEARCHED
            )
        )
        assert audit.detail["manual"] is True
    again = await client.post(f"/api/requests/{intent_id}/search")
    assert again.status_code == 409 and "already running" in again.json()["detail"]
    await finish(database, operations[0].id)
    soon = await client.post(f"/api/requests/{intent_id}/search")
    assert soon.status_code == 409, soon.text
    assert "it can be searched again after" in soon.json()["detail"]
    # The hourly job counts it: not due again until 20 hours after this search.
    assert await run_once() == []
    async with database() as db:
        last = (await last_searched(db, [intent_id]))[intent_id]
    assert await run_once(last + timedelta(hours=20, minutes=1)) == [intent_id]
    assert MANUAL_COOLDOWN == timedelta(minutes=10)


async def test_search_now_is_for_the_owner_and_administrators_only(
    client, database, catalog, research_on
):
    from tests.integration.test_acquisition import body as request_body

    created = await client.post(
        "/api/auth/users",
        json={
            "username": "neighbour",
            "display_name": "Neighbour",
            "password": "a long neighbour password",
            "role": "requester",
        },
    )
    assert created.status_code == 201, created.text
    intent_id = await saved(client, await another_work(database, "Lighthouse"))
    other = await session_for("neighbour", "a long neighbour password")
    try:
        refused = await other.post(f"/api/requests/{intent_id}/search")
        assert refused.status_code == 404, refused.text
        # A request still waiting for approval is not searched (D8).
        pending = (await request(other, request_body(catalog, "audio")))["request"]
        assert pending["can_search_now"] is False
        waiting = await other.post(f"/api/requests/{pending['id']}/search")
        assert waiting.status_code == 409 and "approval" in waiting.json()["detail"]
    finally:
        await other.aclose()


async def wrong_author_search(client, database, authorized, catalog):
    """A quick-add whose only found release names another author: nothing qualifies."""
    from tests.integration.test_quick_add import add

    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    response = await add(client, catalog["work"], "audio")
    assert response.status_code == 202, response.text
    identifier = UUID(response.json()["id"])
    await complete_search(database, identifier, authorized)
    async with database() as db, db.begin():
        parent = await db.get(Operation, identifier)
        rows = await db.scalars(
            select(SourceResult).where(
                SourceResult.operation_id == UUID(parent.payload["search_id"])
            )
        )
        for row in rows:
            row.release_snapshot = {**row.release_snapshot, "authors": ["Someone Else"]}
    await quick_add.run(identifier)
    async with database() as db:
        parent = await db.get(Operation, identifier)
        child = UUID(parent.payload["slots"]["audio"]["operation_id"])
    await automatic_selection.run(child)
    async with database() as db:
        selection = await db.get(Operation, child)
        assert selection.status == "held", selection.message
        return UUID(parent.payload["intent_id"]), selection


async def test_an_administrator_chooses_a_found_release_and_it_downloads_as_the_owner(
    client, database, authorized, catalog, research_on
):
    """T23-2 (2026-12-19; D8 stays): on a waiting request an administrator sees the
    releases the last search found, with why each was rejected, and chooses one. It
    downloads as the request's owner through the normal selection run."""
    from app.domain.admin_pick import CHOSEN

    intent_id, selection = await wrong_author_search(client, database, authorized, catalog)
    view = (await client.get(f"/api/requests/{intent_id}")).json()
    target = view["targets"][0]
    assert target["can_choose_release"] is True, target
    assert "not clearly this book" in (target["details"] or ""), target
    found = (await client.get(f"/api/requests/{intent_id}/releases/audio")).json()
    assert found["state"] == "ready", found
    [item] = found["items"]
    assert item["can_choose"] is True
    assert "The source must corroborate the catalog title and author" in item["reasons"]
    chosen = await client.post(
        f"/api/requests/{intent_id}/releases",
        json={"slot": "audio", "result_id": item["result_id"]},
    )
    assert chosen.status_code == 202, chosen.text
    operation_id = UUID(chosen.json()["operation_id"])
    again = await client.post(
        f"/api/requests/{intent_id}/releases",
        json={"slot": "audio", "result_id": item["result_id"]},
    )
    assert again.status_code == 409, again.text  # its selection is already running
    await automatic_selection.run(operation_id)
    async with database() as db:
        operation = await db.get(Operation, operation_id)
        assert operation.status == "completed", operation.message
        assert operation.owner_id == selection.owner_id
        assert operation.payload["admin_choice"]["result_id"] == item["result_id"]
        assert await db.scalar(select(func.count()).select_from(DownloadAttempt)) == 1
    # T23 (C2): a request with a chosen release or a download is not waiting.
    after = (await client.get(f"/api/requests/{intent_id}")).json()
    assert after["can_search_now"] is False, after["targets"]
    assert after["targets"][0]["can_choose_release"] is False
    async with database() as db:
        audit = await db.scalar(select(AuditEvent).where(AuditEvent.action == CHOSEN))
        assert audit.detail["set_aside"] == item["reasons"]
        # The evidence the replay prints for a rejected release (T23-1).
        decision = selection.payload["decisions"][0]
        assert decision["authors"] == ["Someone Else"]


async def test_members_cannot_list_or_choose_releases(client, database, catalog, research_on):
    created = await client.post(
        "/api/auth/users",
        json={
            "username": "chooser",
            "display_name": "Chooser",
            "password": "a long chooser password",
            "role": "member",
        },
    )
    assert created.status_code == 201, created.text
    intent_id = await saved(client, await another_work(database, "Lighthouse"))
    member = await session_for("chooser", "a long chooser password")
    try:
        listed = await member.get(f"/api/requests/{intent_id}/releases/audio")
        assert listed.status_code == 403, listed.text
        chosen = await member.post(
            f"/api/requests/{intent_id}/releases", json={"slot": "audio", "result_id": str(uuid4())}
        )
        assert chosen.status_code == 403, chosen.text
    finally:
        await member.aclose()


async def test_administrators_are_alerted_once_after_three_searches_without_a_download(
    client, database, research_on
):
    """T23-2: one alert when a request is still waiting after three searches; no repeat
    for the same run of searches, a new one after the request changed."""
    from app.domain.admin_pick import waiting_alert

    intent_id = await saved(client, await another_work(database, "Lighthouse"))

    async def held(status="held", result_id=None):
        async with database() as db, db.begin():
            intent = await db.get(AcquisitionIntent, intent_id)
            operation = Operation(
                owner_id=intent.owner_id,
                kind="acquisition.auto-select",
                idempotency_key=f"t23-{uuid4()}",
                status=status,
                message="No release qualified for automatic download",
                payload={
                    "command": {
                        "intent_id": str(intent_id),
                        "slot": "audio",
                        **({"result_id": result_id} if result_id else {}),
                    },
                    "work": {"title": "Lighthouse"},
                    "decisions": [
                        {"result_id": str(uuid4()), "reasons": ["At least one reported seeder"]}
                    ],
                },
            )
            db.add(operation)
            await db.flush()
            await waiting_alert(db, operation)

    async def alerts():
        async with database() as db:
            return list(
                await db.scalars(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "request.waiting"
                    )
                )
            )

    await held()
    await held()
    assert await alerts() == []
    await held()
    [alert] = await alerts()
    assert alert.payload["title"] == "Lighthouse is still waiting"
    assert alert.payload["message"].startswith("Searched 3 times without a download.")
    await held()
    assert len(await alerts()) == 1  # same run of searches: no repeat
    await held(status="completed")  # the request changed (a download started)
    for _ in range(3):
        await held()
    assert len(await alerts()) == 2


async def test_replay_prints_the_title_and_author_evidence_for_rejected_releases(
    client, database, authorized, catalog, research_on, capsys
):
    """T23-1 (2026-12-19): for each waiting request, the replay prints up to 10
    rejected releases with both sides of the comparison and each check's result."""
    intent_id, _ = await wrong_author_search(client, database, authorized, catalog)
    tool = replay_tool()
    async with database() as db:
        section = await tool.wanted_section(db)
        await db.rollback()
    [entry] = [e for e in section["evidence"] if e["request"] == str(intent_id)]
    [target] = entry["targets"]
    assert target["rejected_by_identity"] == target["found"] == 1
    [item] = target["items"]
    assert item["release_authors"] == ["Someone Else"]
    assert item["checks"]["shares_author"] is False
    tool.report_evidence(section["evidence"])
    printed = capsys.readouterr().out
    assert "1 of 1 found releases rejected by the title and author check" in printed
    assert "author shared False" in printed
    # T25-4: an explicit verdict for this build, from the stored source result.
    assert item["this_build"].startswith("rejects ("), item["this_build"]
    assert f"this build: {item['this_build']}" in printed
    # T25-3: the parser census covers the stored release names, read-only.
    async with database() as db:
        names = await tool.names_section(db)
        await db.rollback()
    assert names["total"] >= 1 and sum(names["counts"].values()) == names["total"]
    tool.report_names(names)
    assert "Evidence-first matcher over every stored release name" in capsys.readouterr().out


def test_an_expired_release_gets_a_verdict_from_its_stored_name_and_credits():
    """T25-4: after the source result expired, the title and author are judged again."""
    from app.domain.admin_pick import name_verdict

    crown = {"title": "A Crown Imperilled", "authors": ["Raymond E. Feist"], "series": []}
    named = {"title": "Raymond E Feist - [10 Chaoswar Saga 02] - A Crown Imperilled (epub)"}
    assert name_verdict(named, crown).startswith("accepts the title and author")
    other = {"title": "Raymond E Feist - [Chaoswar Saga 01] - A Kingdom Besieged (epub)"}
    assert name_verdict(other, crown).startswith("rejects (title not found")
    credited = {
        "title": "A Crown Imperilled (Chaoswar Saga 02)",
        "release_title": "A Crown Imperilled (Chaoswar Saga 02)",
        "authors": ["Raymond E. Feist"],
    }
    assert name_verdict(credited, crown).startswith("accepts the title and author")
    midkemia = {"title": "Midkemia", "authors": ["Raymond E. Feist", "Stephen Abrams"]}
    second = {"title": "x", "release_title": "Midkemia", "authors": ["Stephen Abrams"]}
    assert name_verdict(second, midkemia).startswith("rejects (author: only a co-author")


async def test_needs_attention_lists_waiting_and_paused_requests_and_search_finds_all(
    client, database, research_on
):
    """T25-6 (2026-12-19): Requests -> Needs attention also lists requests waiting with
    no qualifying release and paused ones (the admin bar still counts only downloads and
    review), and a search without the Active limit finds a finished request too."""
    intent_id = await saved(client, await another_work(database, "Lighthouse"))
    async with database() as db, db.begin():
        intent = await db.get(AcquisitionIntent, intent_id)
        slot = (
            await db.scalars(
                select(AcquisitionTarget.slot).where(AcquisitionTarget.intent_id == intent_id)
            )
        ).first()
        db.add(
            Operation(
                owner_id=intent.owner_id,
                kind="acquisition.auto-select",
                idempotency_key=f"t25-{uuid4()}",
                status="held",
                message="No release qualified for automatic download",
                payload={
                    "command": {"intent_id": str(intent_id), "slot": slot},
                    "decisions": [
                        {
                            "result_id": str(uuid4()),
                            "reasons": ["The source must corroborate the catalog title and author"],
                        }
                    ],
                },
            )
        )

    async def listed():
        page = await client.get("/api/requests", params={"status": "attention"})
        assert page.status_code == 200, page.text
        return [item["id"] for item in page.json()["items"]]

    assert str(intent_id) in await listed()
    bar = (await client.get("/api/requests/attention")).json()
    assert bar["total"] == 0, bar  # waiting requests do not raise the admin bar
    async with database() as db, db.begin():
        target = await db.scalar(
            select(AcquisitionTarget).where(AcquisitionTarget.intent_id == intent_id)
        )
        target.state, target.message = "paused", "Paused until the quota resets"
    assert str(intent_id) in await listed()
    # Finished: no longer listed as needing attention, still found by a search.
    async with database() as db, db.begin():
        for reason in await db.scalars(
            select(AcquisitionReason).where(AcquisitionReason.intent_id == intent_id)
        ):
            reason.active = False
    assert str(intent_id) not in await listed()
    active = await client.get("/api/requests", params={"q": "Lighthouse", "active_only": True})
    found = await client.get("/api/requests", params={"q": "Lighthouse"})
    assert str(intent_id) not in [item["id"] for item in active.json()["items"]]
    assert str(intent_id) in [item["id"] for item in found.json()["items"]]
