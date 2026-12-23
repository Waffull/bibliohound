# ruff: noqa: F811
"""Darkwar Saga (2026-12-17): the hourly re-search reopens requests paused by an
empty replacement search, at the same 20-hour pace, keeping the blocklist; holds that
need access, approval or settings stay paused.

Live state reproduced: a download stalled, its release was blocklisted, the replacement
search found nothing that qualified ("No release qualified for automatic download: ...
(This release or its content hash is blocklisted)"), so the recovery is held and the
request paused; the re-search only took "wanted" requests, so nothing searched again.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

from app.config import get_settings
from app.db.models import (
    AcquisitionSelection,
    AcquisitionTarget,
    AuditEvent,
    DownloadRecovery,
    Operation,
    ReleaseBlock,
)
from app.domain import download_recovery, wanted_research
from tests.integration.test_acquisition import catalog  # noqa: F401
from tests.integration.test_acquisition_selections import selection_route  # noqa: F401
from tests.integration.test_automatic_selection import source  # noqa: F401
from tests.integration.test_failed_download_recovery import failed_source  # noqa: F401

pytestmark = pytest.mark.integration

EMPTY = (
    "No release qualified for automatic download: The Darkwar Saga [M4B] (This release or "
    "its content hash is blocklisted), The Darkwar Saga Book 1 (source must corroborate the "
    "catalog title and author) and 4 more"
)


async def held(database, failed_source, message=EMPTY, hours_ago=21):
    """The recovery holds with ``message`` and the request pauses, as on a live install."""
    monkey_search_off = failed_source  # the recovery's own search is not run here
    async with database() as db, db.begin():
        row = await db.get(DownloadRecovery, monkey_search_off["recovery_id"])
        row.evidence = {**row.evidence, "fresh_search": True}
        await download_recovery.hold(db, row, message)
    async with database() as db, db.begin():
        await db.execute(
            update(AuditEvent)
            .where(
                AuditEvent.entity_id == failed_source["recovery_id"],
                AuditEvent.action == download_recovery.GAVE_UP,
            )
            .values(created_at=datetime.now(UTC) - timedelta(hours=hours_ago))
        )
    return await target_of(database, failed_source)


async def target_of(database, failed_source):
    async with database() as db:
        selection = await db.get(AcquisitionSelection, failed_source["selection_id"])
        return await db.get(AcquisitionTarget, selection.target_id)


@pytest.fixture
def research_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "wanted_research_hours", 20)
    monkeypatch.setattr(get_settings(), "wanted_research_batch", 10)


async def test_an_empty_replacement_search_is_searched_again_with_its_blocklist(
    client, database, failed_source, research_on, monkeypatch
):
    from app.domain import book_sources

    target = await held(database, failed_source)
    assert target.state == "paused"
    intent_id = target.intent_id
    async with database() as db:
        blocks = await db.scalar(select(func.count()).select_from(ReleaseBlock))
        preview = await wanted_research.preview(db)
    assert blocks == 1
    (row,) = [item for item in preview["paused"] if item["request"] == str(intent_id)]
    assert row["action"] == "reopen" and row["held"].startswith("No release qualified")

    assert intent_id in await wanted_research.run_once()
    async with database() as db:
        recovery = await db.get(DownloadRecovery, failed_source["recovery_id"])
        assert recovery.state == "queued" and recovery.job_id
        assert recovery.evidence["research_reopened"] == 1
        assert not recovery.search_id and not recovery.replacement_id
        assert await db.scalar(
            select(func.count()).where(
                AuditEvent.entity_id == recovery.id,
                AuditEvent.action == download_recovery.REOPENED,
            )
        )

    # The recovery runs again: a fresh search (never the exhausted saved one), the
    # request is wanted again, and the blocklisted release stays blocklisted.
    seen = []

    async def search(db, user, work_id, body, key):
        # Like the real start(): the same idempotency key returns the same operation.
        seen.append((body, key))
        existing = await db.scalar(select(Operation).where(Operation.idempotency_key == key))
        if existing:
            return existing
        operation = Operation(
            owner_id=user.id, kind="sources.search", idempotency_key=key, status="running"
        )
        operation.payload = {}
        db.add(operation)
        await db.flush()
        return operation

    monkeypatch.setattr(book_sources, "start", search)
    await download_recovery.run(failed_source["recovery_id"])
    assert len(seen) == 1 and str(seen[0][0].request_id) == str(intent_id)
    assert seen[0][1] == f"recovery-search:{failed_source['recovery_id']}:1"
    async with database() as db:
        recovery = await db.get(DownloadRecovery, failed_source["recovery_id"])
        assert recovery.state == "searching" and recovery.search_id, recovery.message
        assert await db.scalar(select(func.count()).select_from(ReleaseBlock)) == blocks
        assert (await db.scalars(select(ReleaseBlock))).one().active
    assert (await target_of(database, failed_source)).state == "wanted"


async def test_it_is_searched_at_most_once_per_20_hours_and_quietly(
    client, database, failed_source, research_on
):
    from app.db.models import NotificationEvent

    await held(database, failed_source, hours_ago=5)
    async with database() as db:
        notices = await db.scalar(select(func.count()).select_from(NotificationEvent))
        (row,) = (await wanted_research.preview(db))["paused"]
    assert row["action"].startswith("reopen after ")
    assert await wanted_research.run_once() == []
    # 20 hours after it gave up, it is reopened; empty again, it holds without a notice.
    later = datetime.now(UTC) + timedelta(hours=16)
    assert len(await wanted_research.run_once(later)) == 1
    async with database() as db, db.begin():
        recovery = await db.get(DownloadRecovery, failed_source["recovery_id"])
        await download_recovery.hold(db, recovery, EMPTY)
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(NotificationEvent)) == notices
    assert (await target_of(database, failed_source)).state == "paused"
    assert await wanted_research.run_once(later) == []


@pytest.mark.parametrize(
    "message",
    [
        "Replacement search failed; review source access",
        "Request access needs attention",
        "Automatic recovery is disabled for this source",
        "An administrator must approve automatic imports for this route",
    ],
)
async def test_holds_that_need_access_approval_or_settings_stay_paused(
    client, database, failed_source, research_on, message
):
    await held(database, failed_source, message=message)
    async with database() as db:
        (row,) = (await wanted_research.preview(db))["paused"]
    assert row["action"] == f"stays paused: {message}"
    assert await wanted_research.run_once() == []
    async with database() as db:
        assert (await db.get(DownloadRecovery, failed_source["recovery_id"])).state == "held"


async def test_replay_shows_the_paused_request_and_what_this_build_does(
    client, database, failed_source, research_on
):
    from tests.integration.test_single_file_acquisition import replay_imports

    await held(database, failed_source)
    module = replay_imports()
    wanted = {}
    await module.replay(get_settings().database_url.get_secret_value(), wanted=wanted)
    (row,) = wanted["section"]["preview"]["paused"]
    assert row["action"] == "reopen"
    import contextlib
    import io

    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        module.report_wanted(wanted["section"])
    text = printed.getvalue()
    assert "Requests paused by a held replacement search (Darkwar rule): 1" in text
    assert "this build: reopen" in text
    assert UUID(row["recovery"]) == failed_source["recovery_id"]


async def test_the_waiting_list_and_the_preview_agree_on_a_paused_request(
    client, database, failed_source, research_on
):
    """T20-2 (2026-12-18): the item 7 list said "paused: No release qualified" while
    the Darkwar section said "reopen". Both now use the Darkwar rule."""
    from app.domain.request_overview import waiting_requests

    target = await held(database, failed_source)
    async with database() as db:
        rows = {row["request"]: row for row in await waiting_requests(db)}
        await db.rollback()
    assert rows[str(target.intent_id)]["action"] == (
        "paused; reopened by the next hourly run (Darkwar rule)"
    )
    # T21-2: the replay's own checks agree, and the hourly run reopens it.
    import contextlib
    import io

    from tests.integration.test_wanted_research import replay_tool

    tool = replay_tool()
    async with database() as db:
        section = await tool.wanted_section(db)
        await db.rollback()
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        tool.report_wanted(section)
    text = printed.getvalue()
    assert "due now agrees with the re-search preview: yes" in text, text
    assert "Darkwar reopens in the next hourly run: 1; agrees with the Darkwar section: yes" in (
        text
    )
    assert "differs:" not in text
    assert target.intent_id in await wanted_research.run_once()
    async with database() as db:
        recovery = await db.get(DownloadRecovery, failed_source["recovery_id"])
        assert recovery.state == "queued"
        recovery.state, recovery.message = "held", EMPTY
        await db.commit()
    await held(database, failed_source, hours_ago=5)
    async with database() as db:
        rows = {row["request"]: row for row in await waiting_requests(db)}
        await db.rollback()
    assert rows[str(target.intent_id)]["action"].startswith(
        "paused; reopened by the hourly run after "
    )
