# ruff: noqa: F811
import asyncio
import contextlib
import json
import time
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, func, select, text, update

from app.adapters.contracts import AdapterError, DownloadFile, FailureKind, SubmissionReceipt
from app.adapters.qbittorrent import QbitState
from app.config import get_settings
from app.db.models import (
    AcquisitionIntent,
    AcquisitionReason,
    AcquisitionReservation,
    AcquisitionSelection,
    DownloadAttempt,
    DownloadIdentityClaim,
    DownloadInspection,
    DownloadMembership,
    DownloadRecovery,
    Integration,
    Operation,
    User,
    Work,
)
from app.domain import download_attempts as downloads
from app.domain.acquisition import reconcile_requests
from app.domain.work_merges import merge_works, preview_merge
from app.jobs.tasks import schedule_downloads
from tests.integration.test_acquisition import catalog  # noqa: F401
from tests.integration.test_acquisition_selections import prepare, selection_route  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
async def selected(client, admin, selection_route, monkeypatch):
    selected = (await prepare(client, selection_route)).json()
    monkeypatch.setattr(get_settings(), "download_dispatch_enabled", True)
    return selected


async def start(client, selected, key="download-fixture-command"):
    return await client.post(
        "/api/acquisition/downloads",
        json={"selection_id": selected["id"]},
        headers={"Idempotency-Key": key},
    )


async def test_retry_history_reads_only_summary_fields_in_one_query(database, selected, tmp_path):
    from app.domain.download_recovery import history

    now = datetime.now(UTC)
    payload = {"files": [{"path": f"chapter-{n}.mp3", "metadata": "x" * 250} for n in range(500)]}
    expected = []
    async with database() as db, db.begin():
        original = await db.get(AcquisitionSelection, UUID(selected["id"]))
        for n in range(20):
            member = AcquisitionSelection(
                owner_id=original.owner_id,
                intent_id=original.intent_id,
                target_id=original.target_id,
                reservation_id=original.reservation_id,
                artifact_id=original.artifact_id,
                downloader_id=original.downloader_id,
                destination_id=original.destination_id,
                command_key=f"retry-{n}",
                command=payload,
                frozen={**original.frozen, **payload, "release": {"title": f"Release {n}"}},
                state="cancelled",
            )
            operation = Operation(
                owner_id=original.owner_id,
                kind="acquisition.download",
                idempotency_key=f"retry-{n}",
            )
            db.add_all([member, operation])
            await db.flush()
            attempt = DownloadAttempt(
                owner_id=original.owner_id,
                selection_id=member.id,
                operation_id=operation.id,
                endpoint_key="fixture",
                state="held",
                message="Transfer held",
                observation=payload,
                receipt=payload,
                recovery_observation=payload,
                created_at=now + timedelta(seconds=n),
            )
            db.add(attempt)
            await db.flush()
            db.add(DownloadMembership(selection_id=member.id, attempt_id=attempt.id))
            if n % 2 == 0:
                db.add(
                    DownloadRecovery(
                        selection_id=member.id,
                        attempt_id=attempt.id,
                        root_selection_id=original.id,
                        state="retried",
                        reason="Replacement selected",
                        message="Trying another release",
                        evidence=payload,
                    )
                )
            expected.append(
                {
                    "attempt_id": str(attempt.id),
                    "selection_id": str(member.id),
                    "release_title": f"Release {n}",
                    "state": "retried" if n % 2 == 0 else "held",
                    "reason": "Replacement selected" if n % 2 == 0 else "Transfer held",
                }
            )
    calls, loaded = [], []
    engine = database.kw["bind"].sync_engine

    def count(*args):
        calls.append(1)

    def capture(row, context):
        loaded.append(
            len(
                json.dumps(
                    {key: value for key, value in vars(row).items() if not key.startswith("_")},
                    default=str,
                )
            )
        )

    async with database() as db:
        original = await db.get(AcquisitionSelection, UUID(selected["id"]))
        event.listen(engine, "before_cursor_execute", count)
        for model in (AcquisitionSelection, DownloadAttempt, DownloadRecovery):
            event.listen(model, "load", capture)
        started = time.perf_counter()
        try:
            observed = await history(db, original)
        finally:
            elapsed = time.perf_counter() - started
            event.remove(engine, "before_cursor_execute", count)
            for model in (AcquisitionSelection, DownloadAttempt, DownloadRecovery):
                event.remove(model, "load", capture)
    assert observed == expected
    metrics = {
        "attempts": 20,
        "sql_statements": len(calls),
        "orm_materialized_bytes": sum(loaded),
        "elapsed_seconds": elapsed,
    }
    (tmp_path / "retry-history-metrics.json").write_text(json.dumps(metrics))
    assert len(calls) == 1, "Retry history issued a recovery lookup for each attempt"
    assert sum(loaded) < 50000, "Retry history loaded full manifests and download observations"


class Client:
    def __init__(self, database, descriptor):
        self.database, self.descriptor = database, descriptor
        self.calls, self.states = [], []
        self.fail = None
        self.before_find = None
        self.complete = False
        self.rename = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def capabilities(self):
        return None

    async def find(self, **kwargs):
        self.calls.append("find")
        if self.before_find:
            callback, self.before_find = self.before_find, None
            await callback()
        return self.states

    async def submit(self, content, *, attempt_tag, save_path, category):
        self.calls.append("submit")
        async with self.database() as db:
            attempt = await db.scalar(select(DownloadAttempt))
            assert attempt.state == "submitting" and attempt.external_may_exist
            assert attempt_tag == downloads.attempt_tag(attempt)
            assert (await db.get(AcquisitionSelection, attempt.selection_id)).state == "committed"
        self.states = [
            QbitState(
                external_id=self.descriptor["infohash_v1"],
                infohash_v1=self.descriptor["infohash_v1"],
                state="uploading" if self.complete else "downloading",
                completed=self.complete,
                save_path=save_path,
                files=[
                    DownloadFile(
                        relative_path=item["path"] + (".changed" if self.rename else ""),
                        size_bytes=item["size_bytes"],
                        complete=self.complete,
                    )
                    for item in self.descriptor["files"]
                ],
                tags={attempt_tag},
                category=category,
                auto_managed=False,
                progress=1 if self.complete else 0.25,
                total_bytes=self.descriptor["content_bytes"],
                all_files_selected=True,
            )
        ]
        if self.fail:
            raise self.fail
        return SubmissionReceipt()


@pytest.fixture
async def downloader(database, selected, monkeypatch):
    async with database() as db:
        row = await db.get(AcquisitionSelection, UUID(selected["id"]))
        result = Client(database, row.frozen["descriptor"])
    monkeypatch.setattr(downloads, "QbitClient", lambda *args: result)
    return result


async def row(database, identifier):
    async with database() as db:
        return await db.get(DownloadAttempt, UUID(identifier))


async def test_atomic_idempotent_start_and_private_projection(client, database, selected):
    replies = await asyncio.gather(*(start(client, selected) for _ in range(3)))
    assert all(r.status_code == 202 for r in replies), [r.text for r in replies]
    saved = replies[0].json()
    assert len({r.json()["id"] for r in replies}) == 1
    assert saved["state"] == "queued" and saved["can_cancel"]
    assert (await start(client, selected, "second-command-key")).json()["id"] == saved["id"]
    assert (await start(client, {"id": str(uuid4())}, "second-command-key")).status_code == 409
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(DownloadAttempt)) == 1
        assert await db.scalar(select(func.count()).select_from(DownloadIdentityClaim)) == 1
        attempt = await db.get(DownloadAttempt, UUID(saved["id"]))
        op = await db.get(Operation, attempt.operation_id)
        assert (
            await db.scalar(
                text("SELECT task_name FROM book_queue.procrastinate_jobs WHERE id=:id"),
                {"id": op.job_id},
            )
            == "acquisition.download"
        )
    assert (await client.delete("/api/acquisition/selections/" + selected["id"])).status_code == 409
    await reconcile_requests()
    async with database() as db:
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        assert (await db.get(AcquisitionReservation, selection.reservation_id)).state == "committed"
    for forbidden in ("private", "/downloads", "torrent_hash", "receipt", "endpoint_key"):
        assert forbidden not in replies[0].text


async def test_rolled_back_start_leaves_no_attempt_claim_or_job(database, selected, admin):
    async with database() as db:
        actor = await db.get(User, UUID(admin["id"]))
        attempt = await downloads.start(db, actor, UUID(selected["id"]), "rollback-download-key")
        identifier, operation_id = attempt.id, attempt.operation_id
        await db.rollback()
    async with database() as db:
        assert await db.get(DownloadAttempt, identifier) is None
        assert await db.get(Operation, operation_id) is None
        assert await db.scalar(select(func.count()).select_from(DownloadIdentityClaim)) == 0
        assert (await db.get(AcquisitionSelection, UUID(selected["id"]))).state == "prepared"


async def test_submit_once_and_concurrent_redelivery_only_observes(
    client, database, selected, downloader
):
    saved = (await start(client, selected)).json()
    await asyncio.gather(*(downloads.run(UUID(saved["id"])) for _ in range(3)))
    await downloads.run(UUID(saved["id"]))
    assert downloader.calls.count("submit") == 1
    assert (await row(database, saved["id"])).state == "downloading"
    assert (await client.delete("/api/acquisition/downloads/" + saved["id"])).status_code == 409
    assert not (await client.get("/api/acquisition/downloads/" + saved["id"])).json()["can_cancel"]


async def test_lost_response_reconciles_without_second_add(client, database, selected, downloader):
    saved = (await start(client, selected)).json()
    downloader.fail = AdapterError(FailureKind.UNCERTAIN, "Submission response was lost")
    await downloads.run(UUID(saved["id"]))
    assert (await row(database, saved["id"])).state == "uncertain"
    await downloads.run(UUID(saved["id"]))
    assert (await row(database, saved["id"])).state == "downloading"
    assert downloader.calls.count("submit") == 1


@pytest.mark.parametrize("submitted", [False, True])
async def test_disabled_downloader_blocks_new_dispatch_but_observes_existing_transfer(
    client, database, selected, selection_route, downloader, submitted
):
    from app.db.models import ImportDestination

    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        destination = await db.get(ImportDestination, selection.destination_id)
        destination.probe = {
            **destination.probe,
            "setup_downloader": {
                "id": str(selection.downloader_id),
                "generation": 1,
                "mapping": selection.frozen["mapping"],
            },
        }
    saved = (await start(client, selected)).json()
    identifier = UUID(saved["id"])
    if submitted:
        await downloads.run(identifier)
        assert downloader.calls.count("submit") == 1
    connection = (await client.get("/api/downloaders")).json()[0]
    disabled = await client.put(
        f"/api/downloaders/{connection['id']}",
        json={
            "name": connection["name"],
            "base_url": connection["base_url"],
            "category": connection["category"],
            "enabled": False,
            "expected_generation": connection["generation"],
        },
    )
    assert disabled.status_code == 200, disabled.text
    options = (await client.get("/api/acquisition/selections/options")).json()
    assert not any(item["id"] == connection["id"] for item in options["downloaders"])
    assert (await prepare(client, selection_route, "disabled-selection")).status_code == 409
    previous_calls = len(downloader.calls)
    await downloads.run(identifier)
    observed = await row(database, saved["id"])
    if submitted:
        assert observed.state == "downloading"
        assert downloader.calls[previous_calls:] == ["find"]
        assert downloader.calls.count("submit") == 1
        assert not (await client.get(f"/api/acquisition/downloads/{identifier}")).json()[
            "can_repair"
        ]
        request = (await client.get(f"/api/requests/{selection_route['intent_id']}")).json()
        assert not any(target["can_repair"] for target in request["targets"])
        # Credential edits still invalidate the frozen route while disabled.
        async with database() as db, db.begin():
            current = await db.get(Integration, UUID(connection["id"]))
            current.credential_generation += 1
        await downloads.run(identifier)
        assert (await row(database, saved["id"])).state == "held"
        assert (await client.get(f"/api/acquisition/downloads/{identifier}")).json()["can_repair"]
        request = (await client.get(f"/api/requests/{selection_route['intent_id']}")).json()
        assert any(target["can_repair"] for target in request["targets"])
    else:
        assert observed.state == "held"
        assert not downloader.calls


@pytest.mark.parametrize("automatic_import", [False, True])
async def test_disabled_downloader_completion_continues_existing_import_approval(
    client, database, selected, selection_route, downloader, automatic_import
):
    from app.db.models import AutomaticImport, ImportDestination
    from app.importing import automatic
    from tests.integration.test_automatic_imports import policy

    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        destination = await db.get(ImportDestination, selection.destination_id)
        destination.probe = {
            **destination.probe,
            "setup_downloader": {
                "id": str(selection.downloader_id),
                "generation": 1,
                "mapping": selection.frozen["mapping"],
            },
        }
    if automatic_import:
        approved = await policy(client, selection_route)
        assert approved.status_code == 200, approved.text
    saved = (await start(client, selected)).json()
    await downloads.run(UUID(saved["id"]))
    connection = (await client.get("/api/downloaders")).json()[0]
    disabled = await client.put(
        f"/api/downloaders/{connection['id']}",
        json={
            "name": connection["name"],
            "base_url": connection["base_url"],
            "category": connection["category"],
            "enabled": False,
            "expected_generation": connection["generation"],
        },
    )
    assert disabled.status_code == 200, disabled.text
    downloader.states[0].completed = True
    downloader.states[0].state = "uploading"
    for file in downloader.states[0].files:
        file.complete = True
    await downloads.run(UUID(saved["id"]))
    assert (await row(database, saved["id"])).state == "complete"
    assert downloader.calls.count("submit") == 1
    async with database() as db:
        if automatic_import:
            job = await db.scalar(select(AutomaticImport))
            assert job and job.state == "queued"
            await automatic.check_policy(db, job)
        else:
            assert (await db.get(DownloadAttempt, UUID(saved["id"]))).inspection_id


async def test_missing_uncertain_transfer_never_resubmits(client, database, selected, downloader):
    saved = (await start(client, selected)).json()
    downloader.fail = TimeoutError()
    await downloads.run(UUID(saved["id"]))
    downloader.states = []
    for _ in range(3):
        await downloads.run(UUID(saved["id"]))
    assert (await row(database, saved["id"])).state == "uncertain"
    assert downloader.calls.count("submit") == 1


async def test_worker_crash_after_add_preserves_irreversible_boundary(
    client, database, selected, downloader
):
    class Crash(BaseException):
        pass

    saved = (await start(client, selected)).json()
    downloader.fail = Crash()
    with pytest.raises(Crash):
        await downloads.run(UUID(saved["id"]))
    crashed = await row(database, saved["id"])
    assert crashed.external_may_exist and crashed.state == "submitting"
    await downloads.run(crashed.id)
    assert downloader.calls.count("submit") == 1
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, crashed.id)
        attempt.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await downloads.run(crashed.id)
    assert (await row(database, saved["id"])).state == "downloading"
    assert downloader.calls.count("submit") == 1


async def test_cancel_during_preflight_prevents_add_and_releases_claims(
    client, database, selected, downloader
):
    saved = (await start(client, selected)).json()

    async def cancel():
        assert (await client.delete("/api/acquisition/downloads/" + saved["id"])).status_code == 200

    downloader.before_find = cancel
    await downloads.run(UUID(saved["id"]))
    assert "submit" not in downloader.calls
    assert (await row(database, saved["id"])).state == "cancelled"
    assert (await start(client, selected)).json()["state"] == "cancelled"
    async with database() as db:
        assert not await db.scalar(select(DownloadIdentityClaim.active))


@pytest.mark.parametrize("change", ["settings", "permission", "reason", "recovery", "disable"])
async def test_recheck_authority_after_network_preflight(
    client, database, selected, downloader, change, monkeypatch
):
    saved = (await start(client, selected)).json()

    async def mutate():
        if change in {"recovery", "disable"}:
            monkeypatch.setattr(
                get_settings(),
                "recovery_mode" if change == "recovery" else "download_dispatch_enabled",
                change == "recovery",
            )
            return
        async with database() as db, db.begin():
            selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
            if change == "settings":
                (await db.get(Integration, selection.downloader_id)).credential_generation += 1
            elif change == "permission":
                (await db.get(User, selection.owner_id)).role = "viewer"
            else:
                reason = await db.scalar(
                    select(AcquisitionReason).where(
                        AcquisitionReason.intent_id == selection.intent_id
                    )
                )
                reason.active = False

    downloader.before_find = mutate
    await downloads.run(UUID(saved["id"]))
    attempt = await row(database, saved["id"])
    assert attempt.state == "held" and not attempt.external_may_exist
    assert "submit" not in downloader.calls


async def test_unrelated_existing_torrent_is_not_adopted(client, database, selected, downloader):
    saved = (await start(client, selected)).json()
    downloader.states = [
        QbitState(
            external_id=downloader.descriptor["infohash_v1"],
            infohash_v1=downloader.descriptor["infohash_v1"],
            state="downloading",
            completed=False,
            save_path="/downloads",
            files=[],
            tags=set(),
            category="book-search",
            auto_managed=False,
            progress=0.2,
            total_bytes=24,
            all_files_selected=True,
        )
    ]
    await downloads.run(UUID(saved["id"]))
    assert (await row(database, saved["id"])).state == "held"
    assert "submit" not in downloader.calls


async def test_completion_enqueues_review_not_ownership(client, database, selected, downloader):
    saved = (await start(client, selected)).json()
    downloader.complete = True
    await downloads.run(UUID(saved["id"]))
    attempt = await row(database, saved["id"])
    assert attempt.state == "complete" and attempt.inspection_id
    async with database() as db:
        inspection = await db.get(DownloadInspection, attempt.inspection_id)
        assert inspection.relative_path == downloader.descriptor["name"]
        assert inspection.state == "queued"
        assert (await db.get(Operation, inspection.operation_id)).job_id
    await downloads.run(attempt.id)
    assert downloader.calls.count("submit") == 1
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(DownloadInspection)) == 1
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        intent = await db.get(AcquisitionIntent, selection.intent_id)
    detail = (await client.get("/api/requests/" + str(intent.id))).json()
    assert detail["targets"][0]["state"] == "wanted"
    # T38: the status names the real stage (downloaded, no automatic import yet).
    assert detail["targets"][0]["message"] == "Downloaded; waiting for the import to start."
    assert detail["targets"][0]["source_artifact_id"] == str(selection.artifact_id)


async def test_changed_completed_paths_are_held(client, database, selected, downloader):
    saved = (await start(client, selected)).json()
    downloader.complete = downloader.rename = True
    await downloads.run(UUID(saved["id"]))
    attempt = await row(database, saved["id"])
    assert attempt.state == "held" and attempt.inspection_id is None


async def test_duplicate_can_merge_into_a_book_with_an_outstanding_download(
    client, database, selected, admin
):
    assert (await start(client, selected)).status_code == 202
    async with database() as db:
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        holder = UUID(selection.frozen["work_id"])
        duplicate = Work(
            title="Cloud Atlas (Unabridged)",
            authors=["David Mitchell"],
            provisional=True,
            catalog_public=False,
        )
        db.add(duplicate)
        await db.flush()
        duplicate_id = duplicate.id
        preview = await preview_merge(db, duplicate_id, holder, UUID(admin["id"]))
        await merge_works(db, UUID(admin["id"]), duplicate_id, holder, preview["revision"])
        await db.commit()
    async with database() as db:
        assert (await db.get(Work, duplicate_id)).redirect_to == holder
        assert await db.scalar(
            select(AcquisitionReservation).where(
                AcquisitionReservation.work_id == holder,
                AcquisitionReservation.state == "committed",
            )
        )
        assert (await db.get(AcquisitionSelection, UUID(selected["id"]))).state == "committed"


async def test_identity_merge_cannot_release_inflight_reservation(
    client, database, selected, admin
):
    await start(client, selected)
    async with database() as db:
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        work = Work(title="Separate title", authors=["Another author"])
        db.add(work)
        await db.commit()
        source, target = UUID(selection.frozen["work_id"]), work.id
        preview = await preview_merge(db, source, target, UUID(admin["id"]))
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="Resolve outstanding"):
            await merge_works(db, UUID(admin["id"]), source, target, preview["revision"])
        await db.rollback()
    async with database() as db:
        assert (await db.get(Work, source)).redirect_to is None


async def test_due_monitor_scheduler_does_not_duplicate_live_job(client, database, selected):
    saved = (await start(client, selected)).json()
    attempt = await row(database, saved["id"])
    async with database() as db:
        original = (await db.get(Operation, attempt.operation_id)).job_id
    await schedule_downloads(0)
    async with database() as db, db.begin():
        assert (await db.get(Operation, attempt.operation_id)).job_id == original
        await db.execute(
            text("UPDATE book_queue.procrastinate_jobs SET status='succeeded' WHERE id=:id"),
            {"id": original},
        )
    await schedule_downloads(0)
    async with database() as db:
        assert (await db.get(Operation, attempt.operation_id)).job_id != original


@pytest.mark.parametrize("busy", [False, True])
async def test_download_scheduler_skips_busy_window_and_avoids_manifest_reads(
    database, selected, tmp_path, busy
):
    from app.jobs.queue import enqueue

    payload = {"files": [{"path": f"chapter-{n}.mp3", "metadata": "x" * 250} for n in range(500)]}
    due = datetime.now(UTC) - timedelta(minutes=2)
    queued, eligible = {}, {}
    async with database() as db, db.begin():
        original = await db.get(AcquisitionSelection, UUID(selected["id"]))
        for n in range(21 if busy else 20):
            member = AcquisitionSelection(
                owner_id=original.owner_id,
                intent_id=original.intent_id,
                target_id=original.target_id,
                reservation_id=original.reservation_id,
                artifact_id=original.artifact_id,
                downloader_id=original.downloader_id,
                destination_id=original.destination_id,
                command_key=f"scheduler-{n}",
                command={},
                frozen=original.frozen,
                state="cancelled",
            )
            operation = Operation(
                owner_id=original.owner_id,
                kind="acquisition.download",
                idempotency_key=f"scheduler-{n}",
                payload=payload,
            )
            db.add_all([member, operation])
            await db.flush()
            attempt = DownloadAttempt(
                owner_id=original.owner_id,
                selection_id=member.id,
                operation_id=operation.id,
                endpoint_key="fixture",
                state="held",
                next_check_at=due + timedelta(seconds=n),
                observation=payload,
                receipt=payload,
                recovery_observation=payload,
            )
            db.add(attempt)
            await db.flush()
            if busy and n < 20:
                operation.job_id = await enqueue(
                    db, "acquisition.download", attempt_id=str(attempt.id)
                )
                queued[operation.id] = operation.job_id
            else:
                eligible[operation.id] = attempt.id
        if queued:
            await db.execute(
                text("UPDATE book_queue.procrastinate_jobs SET status='doing' WHERE id=:id"),
                {"id": next(iter(queued.values()))},
            )
    calls, loaded = [], []
    engine = database.kw["bind"].sync_engine

    def count(*args):
        calls.append(1)

    def capture(row, context):
        # Retain loaded state for measuring after the timed scheduler has finished.
        loaded.append({key: value for key, value in vars(row).items() if not key.startswith("_")})

    event.listen(engine, "before_cursor_execute", count)
    for model in (DownloadAttempt, Operation):
        event.listen(model, "load", capture)
    started = time.perf_counter()
    try:
        await schedule_downloads(0)
    finally:
        elapsed = time.perf_counter() - started
        event.remove(engine, "before_cursor_execute", count)
        for model in (DownloadAttempt, Operation):
            event.remove(model, "load", capture)
    metrics = {
        "busy_window": busy,
        "eligible": len(eligible),
        "sql_statements": len(calls),
        "orm_materialized_bytes": len(json.dumps(loaded, default=str)),
        "elapsed_seconds": elapsed,
    }
    (tmp_path / "download-scheduler-metrics.json").write_text(json.dumps(metrics))
    async with database() as db:
        for operation_id, previous in queued.items():
            assert (await db.get(Operation, operation_id)).job_id == previous
        for operation_id, attempt_id in eligible.items():
            assert (await db.get(Operation, operation_id)).job_id is not None, (
                "Busy jobs starved a later eligible download"
            )
            assert (await db.get(DownloadAttempt, attempt_id)).next_check_at > datetime.now(UTC)
    assert metrics["orm_materialized_bytes"] < 50000, "Scheduler loaded full download evidence"
    # When those monitor jobs finish, concurrent scheduler ticks must enqueue
    # each due attempt once, while leaving queued/running neighbors alone.
    async with database() as db, db.begin():
        for job_id in await db.scalars(select(Operation.job_id).where(Operation.id.in_(eligible))):
            await db.execute(
                text("UPDATE book_queue.procrastinate_jobs SET status='succeeded' WHERE id=:id"),
                {"id": job_id},
            )
        await db.execute(
            update(DownloadAttempt)
            .where(DownloadAttempt.id.in_(eligible.values()))
            .values(next_check_at=due)
        )
    await asyncio.gather(schedule_downloads(1), schedule_downloads(2))
    async with database() as db:
        assert await db.scalar(
            text(
                "SELECT count(*) FROM book_queue.procrastinate_jobs "
                "WHERE task_name='acquisition.download'"
            )
        ) == len(queued) + 2 * len(eligible)


async def test_same_torrent_for_another_work_and_connection_alias_is_claimed_once(
    client, database, selected, selection_route, catalog
):
    from tests.integration.test_acquisition import body, request

    first = (await start(client, selected)).json()
    async with database() as db, db.begin():
        work = Work(title="Another book in the same pack", authors=["Fixture Writer"])
        db.add(work)
        original = await db.get(Integration, UUID(selection_route["downloader_id"]))
        alias = Integration(
            kind="qbittorrent",
            name="Same URL alias",
            credential_generation=1,
            base_url=original.base_url,
            encrypted_secrets=original.encrypted_secrets,
            config=original.config,
            status="connected",
        )
        db.add(alias)
        await db.flush()
        work_id, alias_id = work.id, alias.id
    intent = await request(
        client,
        body({**catalog, "work": work_id}, "audio", audio_library_id=str(catalog["library"])),
    )
    second = (
        await prepare(
            client,
            {
                **selection_route,
                "intent_id": intent["request"]["id"],
                "confirmed_work_id": str(work_id),
                "downloader_id": str(alias_id),
            },
            "second-pack-selection",
        )
    ).json()
    refused = await start(client, second, "second-pack-download")
    assert refused.status_code == 409, refused.text
    assert first["id"] not in refused.text
    assert (await client.delete("/api/acquisition/downloads/" + first["id"])).status_code == 200
    assert (await start(client, second, "second-pack-download")).status_code == 202


@contextlib.asynccontextmanager
async def other_session(client, database, username, role):
    import httpx

    from app.security import hash_password

    async with database() as db, db.begin():
        db.add(
            User(
                username=username,
                display_name=username.replace("-", " ").title(),
                role=role,
                password_hash=hash_password("another long password"),
            )
        )
    other = httpx.AsyncClient(
        transport=client._transport,
        base_url="http://testserver",
        headers={"Origin": "http://testserver"},
    )
    login = await other.post(
        "/api/auth/login", json={"username": username, "password": "another long password"}
    )
    other.headers["X-CSRF-Token"] = login.json()["csrf_token"]
    try:
        yield other
    finally:
        await other.aclose()


async def test_other_owner_cannot_read_cancel_or_recheck(client, database, selected):
    saved = (await start(client, selected)).json()
    path = "/api/acquisition/downloads/" + saved["id"]
    async with other_session(client, database, "other-member", "member") as other:
        assert (await other.get(path)).status_code == 404
        assert (await other.delete(path)).status_code == 404
        assert (await other.post(path + "/recheck")).status_code == 404
        assert (await other.get("/api/acquisition/downloads")).json()["total"] == 0
        assert (await start(other, selected)).status_code == 404


async def test_admin_views_but_cannot_cancel_or_start_another_users_download(
    client, database, selected
):
    """D7c: an admin may view any download and Recheck a held one; Cancel stays owner-only."""
    saved = (await start(client, selected)).json()
    path = "/api/acquisition/downloads/" + saved["id"]
    async with other_session(client, database, "other-admin", "admin") as other:
        viewed = await other.get(path)
        assert viewed.status_code == 200, viewed.text
        assert viewed.json()["can_cancel"] is False
        assert viewed.json()["can_recheck"] is False  # queued, not held
        assert (await other.delete(path)).status_code == 404
        assert (await other.post(path + "/recheck")).status_code == 409
        assert (await other.get("/api/acquisition/downloads")).json()["total"] == 0
        assert (await start(other, selected)).status_code == 404


async def held_notifications(database, attempt_id):
    from app.db.models import NotificationEvent

    async with database() as db:
        return await db.scalar(
            select(func.count()).where(
                NotificationEvent.subject_id == attempt_id,
                NotificationEvent.event_type == "operation.held",
            )
        )


@pytest.mark.parametrize("outcome", ["fails-again", "resumes"])
async def test_admin_recheck_of_a_held_download_is_recorded_and_notifies_once(
    client, database, selected, downloader, selection_route, monkeypatch, outcome
):
    from app.db.models import AuditEvent

    saved = (await start(client, selected)).json()
    identifier = UUID(saved["id"])
    await downloads.run(identifier)
    assert (await row(database, saved["id"])).state == "downloading"

    class Unreachable(Client):
        async def find(self, **kwargs):
            raise AdapterError(FailureKind.ROUTE, "qBittorrent rejected the saved address")

    async with database() as db:
        descriptor = (await db.get(AcquisitionSelection, UUID(selected["id"]))).frozen["descriptor"]
    broken = Unreachable(database, descriptor)
    monkeypatch.setattr(downloads, "QbitClient", lambda *args: broken)
    await downloads.run(identifier)
    assert (await row(database, saved["id"])).state == "held"
    announced = await held_notifications(database, identifier)
    assert announced == 1

    path = "/api/acquisition/downloads/" + saved["id"]
    async with other_session(client, database, "night-admin", "admin") as admin:
        card = (await admin.get("/api/requests/" + selection_route["intent_id"])).json()
        assert card["targets"][0]["can_recheck"] is True
        assert card["targets"][0]["can_cancel"] is False
        assert card["targets"][0]["can_view_download_history"] is True
        accepted = await admin.post(path + "/recheck")
        assert accepted.status_code == 202, accepted.text
        admin_id = (await admin.get("/api/auth/me")).json()["user"]["id"]

    attempt = await row(database, saved["id"])
    assert [entry["by"] for entry in attempt.receipt[downloads.ADMIN_RECHECKS]] == [admin_id]
    async with database() as db:
        audit = await db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "acquisition.download.admin-recheck",
                AuditEvent.entity_id == identifier,
            )
        )
        assert str(audit.actor_id) == admin_id
    # The owner sees who rechecked their download.
    notes = (await client.get("/api/requests/" + selection_route["intent_id"])).json()["targets"][
        0
    ]["transfer_notes"]
    assert any(note.startswith("Rechecked by Night Admin (admin) · ") for note in notes)

    if outcome == "resumes":
        monkeypatch.setattr(downloads, "QbitClient", lambda *args: downloader)
    async with database() as db, db.begin():
        (await db.get(DownloadAttempt, identifier)).next_check_at = None
    await downloads.run(identifier)
    expected = "held" if outcome == "fails-again" else "downloading"
    assert (await row(database, saved["id"])).state == expected
    # One "held" notification per hold: a failed admin Recheck sends no second one.
    assert await held_notifications(database, identifier) == announced
    assert downloader.calls.count("submit") == 1


async def test_dispatch_is_disabled_until_explicitly_activated(
    client, database, selected, monkeypatch
):
    monkeypatch.setattr(get_settings(), "download_dispatch_enabled", False)
    response = await start(client, selected)
    assert response.status_code == 409
    assert not (await client.get("/api/acquisition/selections/" + selected["id"])).json()[
        "dispatch_available"
    ]
    async with database() as db:
        assert not await db.scalar(select(DownloadAttempt.id))


async def test_downloader_change_after_submission_holds_identity_and_does_not_follow_new_endpoint(
    client, database, selected, downloader
):
    saved = (await start(client, selected)).json()
    downloader.fail = TimeoutError()
    await downloads.run(UUID(saved["id"]))
    before = list(downloader.calls)
    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        connection = await db.get(Integration, selection.downloader_id)
        connection.base_url = "http://different-downloader.test"
        connection.credential_generation += 1
    await downloads.run(UUID(saved["id"]))
    assert downloader.calls == before
    attempt = await row(database, saved["id"])
    assert attempt.state == "held" and attempt.external_may_exist
    async with database() as db:
        assert await db.scalar(select(DownloadIdentityClaim.active))


async def test_dispatch_history_refuses_lossy_downgrade(client, database, selected):
    from tests.integration.test_correction_migration import legacy_request_policy_fixture, migrate

    await start(client, selected)
    async with database() as db:
        before = await db.scalar(text("SELECT version_num FROM alembic_version"))
    await legacy_request_policy_fixture(database)
    result = await migrate("downgrade", "0017_selections")
    assert result.returncode != 0
    assert "Capacity history requires" in result.stderr
    async with database() as db:
        assert await db.scalar(text("SELECT version_num FROM alembic_version")) == before


async def test_known_padding_is_not_mistaken_for_missing_payload(
    client, database, selected, downloader
):
    import base64

    from app.adapters.torrent_descriptor import inspect_torrent
    from app.db.models import SourceArtifact
    from app.security import encrypt_secrets
    from tests.torrent_fixture import torrent_bytes

    raw = torrent_bytes(
        files=[
            {b"length": 12, b"path": [b"01 - Harbor.m4b"]},
            {b"length": 12, b"path": [b"padding"], b"attr": b"p"},
            {b"length": 12, b"path": [b"02 - Roads.m4b"]},
        ]
    )
    descriptor = (await inspect_torrent(raw)).model_dump(mode="json")
    assert descriptor["padding_bytes"] == 12 and descriptor["content_bytes"] == 24
    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        artifact = await db.get(SourceArtifact, selection.artifact_id)
        artifact.descriptor, artifact.sha256 = descriptor, descriptor["artifact_sha256"]
        artifact.encrypted_content = encrypt_secrets({"torrent": base64.b64encode(raw).decode()})
        selection.frozen = {
            **selection.frozen,
            "descriptor": descriptor,
            "artifact_sha256": descriptor["artifact_sha256"],
        }
    downloader.descriptor = descriptor
    saved = (await start(client, selected)).json()
    await downloads.run(UUID(saved["id"]))
    downloader.states[0] = downloader.states[0].model_copy(
        update={
            "reported_complete": True,
            "completed": False,
            "total_bytes": descriptor["torrent_bytes"],
            "progress": 1,
            "state": "uploading",
            "files": [
                item.model_copy(update={"complete": True}) for item in downloader.states[0].files
            ],
        }
    )
    await downloads.run(UUID(saved["id"]))
    assert (await row(database, saved["id"])).inspection_id
    assert downloader.calls.count("submit") == 1


async def test_single_file_dispatch_hands_off_exact_file_path(
    client, database, selected, downloader
):
    import base64
    import hashlib

    import libtorrent as lt

    from app.adapters.torrent_descriptor import inspect_torrent
    from app.db.models import SourceArtifact
    from app.security import encrypt_secrets

    raw = lt.bencode(
        {
            b"info": {
                b"name": b"Harbor.m4b",
                b"length": 12,
                b"piece length": 16384,
                b"pieces": hashlib.sha1(b"fixture data").digest(),
            }
        }
    )
    descriptor = (await inspect_torrent(raw)).model_dump(mode="json")
    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        artifact = await db.get(SourceArtifact, selection.artifact_id)
        artifact.descriptor, artifact.sha256 = descriptor, descriptor["artifact_sha256"]
        artifact.encrypted_content = encrypt_secrets({"torrent": base64.b64encode(raw).decode()})
        selection.frozen = {
            **selection.frozen,
            "descriptor": descriptor,
            "artifact_sha256": descriptor["artifact_sha256"],
        }
    downloader.descriptor, downloader.complete = descriptor, True
    response = await start(client, selected)
    assert response.status_code == 202, response.text
    await downloads.run(UUID(response.json()["id"]))
    attempt = await row(database, response.json()["id"])
    assert attempt.state == "complete" and attempt.inspection_id
    async with database() as db:
        inspection = await db.get(DownloadInspection, attempt.inspection_id)
        assert inspection.relative_path == "Harbor.m4b"


async def test_removed_attempt_tag_cannot_confirm_or_restart_transfer(
    client, database, selected, downloader
):
    saved = (await start(client, selected)).json()
    await downloads.run(UUID(saved["id"]))
    downloader.states[0].tags = set()
    await downloads.run(UUID(saved["id"]))
    attempt = await row(database, saved["id"])
    assert attempt.state == "uncertain" and attempt.external_may_exist
    assert not attempt.inspection_id
    assert downloader.calls.count("submit") == 1


async def test_download_history_is_filtered_by_book_and_account(client, selected, database):
    from tests.integration.test_discovery import login_member

    response = await start(client, selected)
    assert response.status_code == 202, response.text
    work_id = selected["work_id"]
    history = await client.get("/api/acquisition/downloads", params={"work_id": work_id})
    assert history.status_code == 200
    assert history.json()["total"] == 1
    async with database() as db:
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        assert history.json()["items"][0]["source"] == selection.frozen["release"]["source"]
    unrelated = await client.get("/api/acquisition/downloads", params={"work_id": str(uuid4())})
    assert unrelated.json()["total"] == 0
    await login_member(client)
    assert (await client.get("/api/acquisition/downloads", params={"work_id": work_id})).json()[
        "total"
    ] == 0


@pytest.mark.parametrize("change", ["withdraw", "disable-dispatch"])
async def test_selected_transfer_rechecks_authority_before_start(
    client, database, selected, monkeypatch, change
):
    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        descriptor = selection.frozen["descriptor"]
        paths = [f["path"] for f in descriptor["files"]]
        selection.frozen = {**selection.frozen, "selected_paths": paths}
        intent_id = selection.intent_id

    class StoppedClient(Client):
        async def submit(self, content, *, stopped=False, **kwargs):
            assert stopped
            receipt = await super().submit(content, **kwargs)
            self.states[0].state = "stoppedDL"
            for i, file in enumerate(self.states[0].files):
                file.index, file.priority = i, 1
            return receipt

        async def select_files(self, state, expected, paths):
            assert state.state == "stoppedDL"
            if change == "withdraw":
                async with database() as db, db.begin():
                    for reason in await db.scalars(
                        select(AcquisitionReason).where(AcquisitionReason.intent_id == intent_id)
                    ):
                        reason.active = False
            else:
                monkeypatch.setattr(get_settings(), "download_dispatch_enabled", False)

        async def start_transfer(self, key):
            self.calls.append("started-after-revocation")
            self.states[0].state = "downloading"

    downloader = StoppedClient(database, descriptor)
    monkeypatch.setattr(downloads, "QbitClient", lambda *args: downloader)
    response = await start(client, selected)
    assert response.status_code == 202, response.text
    await downloads.run(UUID(response.json()["id"]))
    assert "started-after-revocation" not in downloader.calls
    assert downloader.states[0].state == "stoppedDL"
    saved = await row(database, response.json()["id"])
    assert saved.state == "held"
    assert not (saved.receipt or {}).get("file_selection_start_attempted")


@pytest.mark.parametrize("outcome", ["started", "never-started", "paused-later"])
async def test_collection_start_acknowledgement_keeps_polling_without_restarting(
    client, database, selected, monkeypatch, outcome
):
    async with database() as db, db.begin():
        selection = await db.get(AcquisitionSelection, UUID(selected["id"]))
        descriptor = selection.frozen["descriptor"]
        selection.frozen = {
            **selection.frozen,
            "selected_paths": [f["path"] for f in descriptor["files"]],
        }

    class DelayedStartClient(Client):
        async def submit(self, content, *, stopped=False, **kwargs):
            assert stopped
            receipt = await super().submit(content, **kwargs)
            self.states[0].state = "stoppedDL"
            for i, file in enumerate(self.states[0].files):
                file.index, file.priority = i, 1
            return receipt

        async def select_files(self, state, expected, paths):
            self.calls.append("select-files")

        async def start_transfer(self, key):
            self.calls.append("start-transfer")
            # Successful API acknowledgement; the status snapshot still lags.

    downloader = DelayedStartClient(database, descriptor)
    monkeypatch.setattr(downloads, "QbitClient", lambda *args: downloader)
    response = await start(client, selected)
    identifier = UUID(response.json()["id"])
    await downloads.run(identifier)
    saved = await row(database, str(identifier))
    assert saved.state == "downloading" and saved.next_check_at is not None
    assert not saved.receipt.get("file_selection_start_observed")
    if outcome == "never-started":
        async with database() as db, db.begin():
            saved = await db.get(DownloadAttempt, identifier)
            saved.receipt = {
                **saved.receipt,
                "file_selection_start_requested_at": (
                    datetime.now(UTC) - timedelta(minutes=3)
                ).isoformat(),
            }
    else:
        downloader.states[0].state = "downloading"
    await downloads.run(identifier)
    saved = await row(database, str(identifier))
    assert saved.state == ("held" if outcome == "never-started" else "downloading")
    if outcome == "paused-later":
        downloader.states[0].state = "stoppedDL"
        await downloads.run(identifier)
        assert (await row(database, str(identifier))).state == "held"
    assert downloader.calls.count("submit") == 1
    assert downloader.calls.count("select-files") == 1
    assert downloader.calls.count("start-transfer") == 1


def unreachable_qbittorrent(monkeypatch, failure):
    """The real qBittorrent adapter, talking to a client whose Web API hangs or is down (#80)."""
    import httpx

    from app.adapters.qbittorrent import QbitClient

    def handler(request):
        raise failure("fixture", request=request)

    monkeypatch.setattr(
        downloads,
        "QbitClient",
        lambda *args: QbitClient(*args, transport=httpx.MockTransport(handler)),
    )


async def submitted(client, database, selected, downloader):
    saved = (await start(client, selected)).json()
    await downloads.run(UUID(saved["id"]))
    attempt = await row(database, saved["id"])
    assert attempt.state == "downloading"
    return attempt.id


async def held_events(database, attempt_id):
    from app.db.models import NotificationEvent

    async with database() as db:
        return await db.scalar(
            select(func.count()).where(
                NotificationEvent.subject_id == attempt_id,
                NotificationEvent.event_type == "operation.held",
            )
        )


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("ReadTimeout", "qBittorrent did not respond in time."),
        ("ConnectError", "qBittorrent could not be reached."),
    ],
)
async def test_status_check_timeout_backs_off_instead_of_holding(
    client, database, selected, downloader, monkeypatch, failure, message
):
    import httpx

    identifier = await submitted(client, database, selected, downloader)
    unreachable_qbittorrent(monkeypatch, getattr(httpx, failure))
    for count, minutes in [(1, 1), (2, 2), (3, 4)]:
        before = datetime.now(UTC)
        await downloads.run(identifier)
        attempt = await row(database, str(identifier))
        assert attempt.state == "downloading", attempt.message
        assert attempt.message.startswith(message)
        assert attempt.receipt[downloads.STATUS_FAILURES]["count"] == count
        wait = attempt.next_check_at - before
        assert timedelta(minutes=minutes) <= wait < timedelta(minutes=minutes, seconds=30)
    assert downloader.calls.count("submit") == 1
    assert await held_events(database, identifier) == 0


async def test_backoff_is_capped_and_cleared_by_a_successful_check(
    client, database, selected, downloader, monkeypatch
):
    import httpx

    identifier = await submitted(client, database, selected, downloader)
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, identifier)
        attempt.receipt = {
            **(attempt.receipt or {}),
            downloads.STATUS_FAILURES: {"count": 9, "since": datetime.now(UTC).isoformat()},
        }
    unreachable_qbittorrent(monkeypatch, httpx.ReadTimeout)
    before = datetime.now(UTC)
    await downloads.run(identifier)
    attempt = await row(database, str(identifier))
    assert attempt.next_check_at - before <= downloads.STATUS_RETRY_MAX + timedelta(seconds=30)
    assert attempt.next_check_at - before >= downloads.STATUS_RETRY_MAX
    monkeypatch.setattr(downloads, "QbitClient", lambda *args: downloader)
    await downloads.run(identifier)
    attempt = await row(database, str(identifier))
    assert attempt.state == "downloading"
    assert downloads.STATUS_FAILURES not in (attempt.receipt or {})
    assert downloader.calls.count("submit") == 1


@pytest.mark.parametrize("previous", ["downloading", "uncertain"])
async def test_status_checks_park_after_a_day_and_notify_once(
    client, database, selected, downloader, monkeypatch, previous
):
    import httpx

    identifier = await submitted(client, database, selected, downloader)
    since = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, identifier)
        attempt.state = previous
        attempt.receipt = {
            **(attempt.receipt or {}),
            downloads.STATUS_FAILURES: {"count": 40, "since": since},
        }
    unreachable_qbittorrent(monkeypatch, httpx.ReadTimeout)
    before = await held_events(database, identifier)
    await downloads.run(identifier)
    attempt = await row(database, str(identifier))
    assert attempt.state == "held" and attempt.next_check_at is None
    assert "Recheck" in attempt.message and len(attempt.message) <= 300
    assert await held_events(database, identifier) == before + 1
    # A later Recheck that fails again parks it again without a second notification.
    await downloads.run(identifier)
    assert (await row(database, str(identifier))).state == "held"
    assert await held_events(database, identifier) == before + 1
    assert downloader.calls.count("submit") == 1


async def park(database, identifier, since):
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, identifier)
        attempt.receipt = {
            **(attempt.receipt or {}),
            downloads.STATUS_FAILURES: {"count": 40, "since": since},
        }


async def test_park_message_shows_the_failure_start_in_utc(
    client, database, selected, downloader, monkeypatch
):
    import httpx

    identifier = await submitted(client, database, selected, downloader)
    # Stored with another offset (as a manual test write did): still printed in UTC.
    started = datetime.now(UTC) - timedelta(hours=25)
    await park(database, identifier, started.astimezone(timezone(timedelta(hours=-5))).isoformat())
    unreachable_qbittorrent(monkeypatch, httpx.ConnectError)
    await downloads.run(identifier)
    attempt = await row(database, str(identifier))
    assert attempt.state == "held"
    assert f"failing since {started:%Y-%m-%d %H:%M} UTC." in attempt.message


@pytest.mark.parametrize(
    ("error", "expect_park"),
    [
        (AdapterError(FailureKind.UNAVAILABLE, "qBittorrent could not be reached."), True),
        (
            HTTPException(409, "Saved acquisition settings changed; review the download route"),
            False,
        ),
    ],
)
async def test_check_refused_before_the_client_call_keeps_its_reason(
    client, database, selected, downloader, monkeypatch, error, expect_park
):
    """T-80 C2: a Recheck of a parked download whose pre-check fails (#80)."""
    identifier = await submitted(client, database, selected, downloader)
    since = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    await park(database, identifier, since)

    async def refused(*args, **kwargs):
        raise error

    monkeypatch.setattr(downloads, "authority", refused)
    await downloads.run(identifier)
    attempt = await row(database, str(identifier))
    assert attempt.state == "held" and attempt.next_check_at is None
    if expect_park:
        # A client outage stays on the back-off/park path: counted, parked, announced once.
        assert attempt.message.startswith("qBittorrent could not be reached. Automatic checks")
        assert attempt.receipt[downloads.STATUS_FAILURES]["count"] == 41
        assert attempt.receipt[downloads.STATUS_FAILURES]["since"] == since
        assert await held_notifications(database, identifier) == 1
        await downloads.run(identifier)
        assert (await row(database, str(identifier))).receipt[downloads.STATUS_FAILURES][
            "count"
        ] == 42
        assert await held_notifications(database, identifier) == 1
    else:
        assert attempt.message == (
            "Download access, request or saved settings need review: "
            "Saved acquisition settings changed; review the download route"
        )
    assert downloader.calls.count("submit") == 1


async def test_legacy_unreachable_holds_are_rearmed_once_and_resume(
    client, database, selected, downloader
):
    from app.jobs.tasks import rearm_downloads

    identifier = await submitted(client, database, selected, downloader)
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, identifier)
        attempt.state, attempt.message = "held", "qBittorrent could not be reached."
        attempt.next_check_at = None
    await rearm_downloads(0)
    attempt = await row(database, str(identifier))
    assert attempt.next_check_at is not None and "rearmed_at" in attempt.receipt
    # Rate-limited: a second sweep within 6 h leaves the row alone.
    async with database() as db, db.begin():
        (await db.get(DownloadAttempt, identifier)).next_check_at = None
    async with database() as db, db.begin():
        assert await downloads.rearm_unreachable(db) == 0
    await downloads.run(identifier)
    attempt = await row(database, str(identifier))
    assert attempt.state == "downloading"
    assert downloader.calls.count("submit") == 1


async def test_other_holds_are_not_rearmed(client, database, selected, downloader):
    identifier = await submitted(client, database, selected, downloader)
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, identifier)
        attempt.state = "held"
        attempt.message = "Downloader identity changed after submission; review it"
        attempt.next_check_at = None
    async with database() as db, db.begin():
        assert await downloads.rearm_unreachable(db) == 0
    assert (await row(database, str(identifier))).next_check_at is None


async def test_normal_download_sends_no_held_notification(client, database, selected, downloader):
    """Status checks of a healthy download never look like a hold (upstream #99)."""
    identifier = await submitted(client, database, selected, downloader)
    for _ in range(3):
        async with database() as db, db.begin():
            (await db.get(DownloadAttempt, identifier)).lease_until = None
        await downloads.run(identifier)
        assert (await row(database, str(identifier))).state == "downloading"
    assert await held_events(database, identifier) == 0


async def test_transfer_appearing_within_the_window_sends_no_notification(
    client, database, selected, downloader
):
    saved = (await start(client, selected)).json()
    identifier = UUID(saved["id"])
    visible, downloader.states = None, []

    async def hide():
        nonlocal visible
        visible, downloader.states = downloader.states, []

    original = downloader.submit

    async def submit(*args, **kwargs):
        receipt = await original(*args, **kwargs)
        await hide()
        return receipt

    downloader.submit = submit
    await downloads.run(identifier)
    attempt = await row(database, saved["id"])
    assert attempt.state == "submitting" and attempt.next_check_at is not None
    assert "submitted_at" in attempt.receipt
    downloader.states = visible
    await downloads.run(identifier)
    assert (await row(database, saved["id"])).state == "downloading"
    assert await held_events(database, identifier) == 0
    assert downloader.calls.count("submit") == 1


async def test_transfer_never_appearing_notifies_once_after_the_window(
    client, database, selected, downloader
):
    identifier = await submitted(client, database, selected, downloader)
    downloader.states = []
    await downloads.run(identifier)
    assert (await row(database, str(identifier))).state == "downloading"
    assert await held_events(database, identifier) == 0
    async with database() as db, db.begin():
        attempt = await db.get(DownloadAttempt, identifier)
        attempt.state = "submitting"
        attempt.receipt = {
            **attempt.receipt,
            "submitted_at": (datetime.now(UTC) - timedelta(minutes=11)).isoformat(),
        }
    for _ in range(3):
        await downloads.run(identifier)
        attempt = await row(database, str(identifier))
        assert attempt.state == "uncertain"
        assert attempt.message.startswith("qBittorrent never showed this download")
    assert await held_events(database, identifier) == 1
    assert downloader.calls.count("submit") == 1
