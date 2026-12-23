"""T42: a published book held because its library was
changing is checked again on its own, with backoff; a split collection request closes."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db.models import (
    AcquisitionIntent,
    AcquisitionTarget,
    AuditEvent,
    ImportDestination,
    ImportEntry,
    ImportRun,
    Operation,
    Version,
    Work,
)
from tests.integration.test_import_destinations import route  # noqa: F401

pytestmark = pytest.mark.integration


async def _entry(db, admin, route, *, state, message, key, token=None, reserved=True):  # noqa: F811
    from app.importing.destinations import destination_configuration

    destination = await db.get(ImportDestination, UUID(route["destination"]["id"]))
    run = ImportRun(owner_id=UUID(admin["id"]), plan_id=UUID(route["plan_id"]),
                    command_key=f"t42-{key}", request={})  # fmt: skip
    operation = Operation(owner_id=UUID(admin["id"]), kind="organization.publish",
                          idempotency_key=f"t42-{key}", status="failed", payload={})  # fmt: skip
    db.add_all([run, operation])
    await db.flush()
    entry = ImportEntry(
        run_id=run.id, group_id=uuid4(), version_id=await db.scalar(select(Version.id)),
        destination_id=destination.id, operation_id=operation.id, state=state, message=message,
        reserved=reserved, specification={"folder": "Writer/Book"},
        configuration={"destination": await destination_configuration(db, destination)},
        expected_metadata={}, receipt={"files": []},
        published_at=datetime.now(UTC) - timedelta(days=1), run_token=token,
    )  # fmt: skip
    db.add(entry)
    await db.flush()
    operation.payload = {"entry_id": str(entry.id)}
    return entry


async def test_library_busy_hold_is_checked_again_on_its_own(
    client,
    admin,
    database,
    route,  # noqa: F811
):
    from app.importing.entry_holds import retry_library_busy

    async with database() as db, db.begin():
        busy = await _entry(db, admin, route, state="held", key="busy",
                            message="Library size changed during sync. Try again.")  # fmt: skip
        other = await _entry(db, admin, route, state="held", key="other",
                             message="Destination exists and belongs to another item",
                             reserved=False)  # fmt: skip
        assert await retry_library_busy(db) == 1
        busy_id, other_id = busy.id, other.id
    async with database() as db:
        busy, other = await db.get(ImportEntry, busy_id), await db.get(ImportEntry, other_id)
        assert busy.state == "awaiting-library"
        assert busy.configuration["confirmation"]["attempts"] == 0
        assert other.state == "held"
        assert await db.scalar(
            select(AuditEvent.id).where(
                AuditEvent.entity_id == busy_id,
                AuditEvent.action == "organization.import.library-recheck",
            )
        )


async def test_a_changing_library_backs_off_and_never_holds(
    client,
    admin,
    database,
    route,  # noqa: F811
):
    from app.importing.execution import CONFIRM_BACKOFF, finish_state

    token = uuid4()
    async with database() as db, db.begin():
        entry = await _entry(db, admin, route, state="awaiting-library", key="backoff",
                             message="Published", token=token)  # fmt: skip
        entry_id = entry.id
    delays = []
    for _ in range(len(CONFIRM_BACKOFF) + 1):
        before = datetime.now(UTC)
        await finish_state(entry_id, token, "awaiting-library", "Library changing", backoff=True)
        async with database() as db, db.begin():
            entry = await db.get(ImportEntry, entry_id)
            assert entry.state == "awaiting-library"
            delays.append(round((entry.next_check_at - before).total_seconds() / 60))
            entry.run_token = token
    assert delays == [1, 2, 4, 8, 15, 15]


async def test_split_collection_request_closes(client, admin, database):
    from app.domain.acquisition import RequestSpec
    from app.domain.collection_books import close_split

    owner = UUID(admin["id"])
    async with database() as db, db.begin():
        work = Work(title="The Darkwar Saga", authors=["Raymond E. Feist"])
        db.add(work)
        await db.flush()
        work_id = work.id
        spec = RequestSpec(mode="ebook").model_dump(mode="json")
        intent = AcquisitionIntent(
            owner_id=owner, work_id=work_id, fingerprint="f" * 64, specification=spec
        )
        db.add(intent)
        await db.flush()
        db.add(AcquisitionTarget(intent_id=intent.id, slot="ebook", state="paused",
                                 message="Verify a supported automatic import route"))  # fmt: skip
        held = Operation(
            owner_id=owner, kind="acquisition.auto-select", idempotency_key="t42-split",
            status="held",
            message="Verify a supported automatic import route before downloading",
            payload={"command": {"intent_id": str(intent.id), "slot": "ebook"}},
        )  # fmt: skip
        db.add(held)
        db.add(AuditEvent(actor_id=owner, action="acquisition.collection.split",
                          entity_id=intent.id,
                          detail={"requests": [str(uuid4()) for _ in range(3)]}))  # fmt: skip
        await db.flush()
        preview = await close_split(db, preview=True)
        assert len(preview) == 1 and len(preview[0]["requests"]) == 3
        await close_split(db)
        target = await db.scalar(
            select(AcquisitionTarget).where(AcquisitionTarget.intent_id == intent.id)
        )
        assert target.state == "cancelled" and "split into 3" in target.message
        assert held.status == "completed"
        assert await close_split(db, preview=True) == []
