"""Item 5 (2026-12-14): the one-time duplicate request cleanup, dry run first."""

# ruff: noqa: F401, F811
from uuid import UUID

import pytest
from sqlalchemy import func, select

from app import duplicate_cleanup
from app.db.models import AcquisitionReason, AcquisitionTarget, AuditEvent, Operation
from tests.integration.test_acquisition import catalog
from tests.integration.test_acquisition_selections import selection_route
from tests.integration.test_automatic_dispatch import authorized
from tests.integration.test_automatic_selection import source
from tests.integration.test_quick_add import add, defaults
from tests.integration.test_wanted_research import finish, research_on

pytestmark = pytest.mark.integration


async def duplicates(client, database, authorized, catalog):
    """Upstream quick add after each change of defaults: three requests for one book."""
    ids = []
    for formats, done in ((["m4b", "mp3"], True), (["flac"], True), (["m4b"], False)):
        await defaults(client, authorized, audio_formats=formats)
        response = await add(client, catalog["work"], "audio")
        assert response.status_code == 202, response.text
        if done:
            await finish(database, UUID(response.json()["id"]))
        async with database() as db:
            ids.append((await db.get(Operation, UUID(response.json()["id"]))).payload["intent_id"])
    assert len(set(ids)) == 3
    return ids


async def state(database, intent_id):
    async with database() as db:
        active = await db.scalar(
            select(func.count()).where(
                AcquisitionReason.intent_id == UUID(intent_id), AcquisitionReason.active.is_(True)
            )
        )
        targets = list(
            await db.scalars(
                select(AcquisitionTarget.state).where(
                    AcquisitionTarget.intent_id == UUID(intent_id)
                )
            )
        )
        return active, targets


async def test_dry_run_changes_nothing_and_apply_keeps_the_oldest(
    client, database, authorized, catalog, research_on, capsys
):
    keep, newer, busy = await duplicates(client, database, authorized, catalog)
    before = [await state(database, item) for item in (keep, newer, busy)]

    planned = await duplicate_cleanup.run(apply=False)
    assert [(line["request"], line["result"]) for line in planned] == [
        (keep, "keep"),
        (newer, "would withdraw"),
        (busy, "leave (busy)"),
    ]
    assert [await state(database, item) for item in (keep, newer, busy)] == before
    async with database() as db:
        assert not await db.scalar(
            select(AuditEvent.id).where(AuditEvent.action == duplicate_cleanup.ACTION)
        )
    duplicate_cleanup.report(planned, apply=False)
    printed = capsys.readouterr().out
    assert "dry run (nothing changed)" in printed and "would withdraw 1" in printed

    applied = await duplicate_cleanup.run(apply=True)
    assert [line["result"] for line in applied] == ["keep", "withdrawn", "leave (busy)"]
    active, targets = await state(database, newer)
    assert active == 0 and set(targets) == {"cancelled"}
    assert await state(database, keep) == before[0]
    assert await state(database, busy) == before[2]
    async with database() as db:
        audit = await db.scalar(
            select(AuditEvent).where(AuditEvent.action == duplicate_cleanup.ACTION)
        )
        assert audit.entity_id == UUID(newer) and audit.detail["kept"] == keep

    # Once is enough: the next run still keeps the oldest and leaves the busy one.
    again = await duplicate_cleanup.run(apply=True)
    assert [line["result"] for line in again] == ["keep", "leave (busy)"]


async def test_no_duplicates_is_a_clean_no_op(client, database, authorized, catalog, capsys):
    assert await duplicate_cleanup.run(apply=True) == []
    duplicate_cleanup.report([], apply=True)
    assert "no duplicate requests" in capsys.readouterr().out


async def test_replay_lists_requests_waiting_for_a_download(
    client, database, authorized, catalog, research_on, capsys
):
    """Item 7 (2026-12-14): never-downloaded requests are in the replay, each with
    what this build does next; read-only."""
    from app.domain.request_overview import waiting_requests
    from tests.integration.test_acquisition import body, request
    from tests.integration.test_request_approvals import session_for
    from tests.integration.test_wanted_research import another_work, replay_tool, saved

    await defaults(client, authorized, audio_formats=["m4b", "mp3"])
    wanted = await saved(client, await another_work(database, "Lighthouse"))
    created = await client.post(
        "/api/auth/users",
        json={
            "username": "family",
            "display_name": "Family Reader",
            "password": "a long family password",
            "role": "requester",
        },
    )
    assert created.status_code == 201, created.text
    reader = await session_for("family", "a long family password")
    try:
        pending = (await request(reader, body(catalog, "audio")))["request"]
    finally:
        await reader.aclose()

    # T15-7 (2026-12-16): a request whose reservation is still held by a download
    # (live: The Correspondent, Heaven's River, held at the import step) is not due.
    held = await saved(client, await another_work(database, "Harbor Watch"))
    async with database() as db, db.begin():
        from app.db.models import AcquisitionReservation

        target = await db.scalar(
            select(AcquisitionTarget).where(AcquisitionTarget.intent_id == held)
        )
        (await db.get(AcquisitionReservation, target.reservation_id)).state = "committed"

    async with database() as db:
        rows = {row["request"]: row for row in await waiting_requests(db)}
        from app.domain import wanted_research

        due = {row["request"] for row in (await wanted_research.preview(db))["due"]}
        await db.rollback()
    assert rows[str(held)]["action"].startswith("not searched: its reservation is committed")
    # Both lists use one rule: "due now" in the list is exactly the preview's due set.
    assert {key for key, row in rows.items() if "(due now)" in row["action"]} == due
    assert str(held) not in due and str(wanted) in due
    assert rows[str(wanted)]["action"] == "searched again in the next hourly runs (due now)"
    assert rows[str(wanted)]["downloads_before"] == 0
    assert rows[pending["id"]]["approval"] == "pending"
    assert rows[pending["id"]]["action"].startswith("waits for an approver")

    tool = replay_tool()
    async with database() as db:
        section = await tool.wanted_section(db)
        await db.rollback()
    assert tool.report_wanted(section) is True
    printed = capsys.readouterr().out
    assert "Requests waiting for a download (item 7): 3" in printed
    assert "due now agrees with the re-search preview: yes" in printed
    assert f"{wanted}  'Lighthouse'" in printed and "never downloaded" in printed


async def test_a_satisfied_duplicate_is_left_alone(
    client, database, authorized, catalog, research_on
):
    """T19 (2026-12-17): Heaven's River and The Correspondent were proposed for
    cancelling while every one of their targets was satisfied. Nothing more downloads, so
    the cleanup leaves them."""
    keep, newer, busy = await duplicates(client, database, authorized, catalog)
    async with database() as db, db.begin():
        for target in await db.scalars(
            select(AcquisitionTarget).where(AcquisitionTarget.intent_id == UUID(newer))
        ):
            target.state = "satisfied"
    before = await state(database, newer)
    applied = await duplicate_cleanup.run(apply=True)
    assert [line["result"] for line in applied] == [
        "keep",
        "leave (satisfied: nothing more downloads)",
        "leave (busy)",
    ]
    assert await state(database, newer) == before
