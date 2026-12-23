"""T41: a route verified again after its settings
changed carries the automatic-import approval over (same generation, audited), and imports
approved earlier may follow an approval given by verifying a download folder."""

from types import SimpleNamespace as NS
from uuid import UUID

from sqlalchemy import select

from app.db.models import AuditEvent, AutomaticImportPolicy, ImportDestination, Integration
from app.importing import policy_defaults, route_holds

PROBE = {"status": "verified", "source_key": "downloads", "source_path": "/downloads",
         "configuration_revision": "b" * 64}  # fmt: skip


async def _destination(db):
    integration = Integration(kind="grimmory", name="Library", base_url="http://library",
                              encrypted_secrets="x")  # fmt: skip
    db.add(integration)
    await db.flush()
    row = ImportDestination(root_key="ebooks", medium="ebook", backend_path="/books",
                            workflow="bookdrop", mode="copy",
                            integration_id=integration.id)  # fmt: skip
    db.add(row)
    await db.flush()
    return row


async def test_reverified_route_keeps_the_approval_generation(database, admin, monkeypatch):
    async def current(db, destination):
        return NS(revision="b" * 64, probe=PROBE, publication_available=True)

    monkeypatch.setattr(policy_defaults, "view", current)
    async with database() as db, db.begin():
        destination = await _destination(db)
        policy = AutomaticImportPolicy(
            destination_id=destination.id, generation=7, enabled=True,
            approved_by=UUID(admin["id"]),
            configuration={"destination_revision": "a" * 64, "source_key": "downloads",
                           "source_path": "/downloads"},
        )  # fmt: skip
        db.add(policy)
        await db.flush()
        await policy_defaults.enable_verified_imports(db, destination, UUID(admin["id"]))
        assert policy.generation == 7
        assert policy.configuration["destination_revision"] == "b" * 64
        event = await db.scalar(select(AuditEvent).where(AuditEvent.entity_id == policy.id))
        assert event.action == "organization.automatic.renewed"
        assert await route_holds.carried_generation(db, policy)


async def test_an_approval_saved_by_hand_is_not_followed(database, admin):
    async with database() as db, db.begin():
        destination = await _destination(db)
        policy = AutomaticImportPolicy(destination_id=destination.id, generation=3,
                                       enabled=True, approved_by=UUID(admin["id"]),
                                       configuration={})  # fmt: skip
        db.add(policy)
        await db.flush()
        db.add(AuditEvent(actor_id=UUID(admin["id"]), action="organization.automatic.approved",
                          entity_id=policy.id, detail={"generation": 3}))  # fmt: skip
        await db.flush()
        assert not await route_holds.carried_generation(db, policy)
    async with database() as db, db.begin():  # a later transaction: a newer timestamp
        policy = await db.scalar(select(AutomaticImportPolicy))
        db.add(AuditEvent(actor_id=UUID(admin["id"]), action="organization.automatic.approved",
                          entity_id=policy.id,
                          detail={"generation": 4, "via": "verified-download-folder"}))  # fmt: skip
        await db.flush()
        assert await route_holds.carried_generation(db, policy)


async def test_retry_import_is_for_administrators_and_needs_a_completed_download(client, admin):
    from uuid import uuid4

    response = await client.post(f"/api/acquisition/downloads/{uuid4()}/retry-import")
    assert response.status_code == 409, response.text
    del client.headers["X-CSRF-Token"]
    client.cookies.clear()
    response = await client.post(f"/api/acquisition/downloads/{uuid4()}/retry-import")
    assert response.status_code in {401, 403}, response.text
