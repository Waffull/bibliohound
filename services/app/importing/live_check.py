"""T38: the running BiblioHound checks each Grimmory and Audiobookshelf
library destination live (the "Connecting to the library" step's read-only checks) and
records the result, so the read-only replay reads the live result instead of needing
BiblioHound's secret key. No database transaction is held across the library calls."""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from app.brand import current_name
from app.db.session import session_factory

logger = logging.getLogger(__name__)
ACTION = "organization.library.live-check"
REFRESH = timedelta(hours=6)  # a new record when the result changes, else every 6 hours


async def _targets():
    from app.db.models import ImportDestination, Library
    from app.importing.staging_repair import destination_integration
    from app.importing.storage import storage_route, storage_settings

    async with session_factory()() as db:
        settings = await storage_settings(db)
        out = []
        for row in await db.scalars(
            select(ImportDestination).where(
                ImportDestination.deleted_at.is_(None), ImportDestination.enabled.is_(True)
            )
        ):
            integration = await destination_integration(db, row)
            if integration is None or integration.kind not in {"grimmory", "audiobookshelf"}:
                continue
            library = await db.get(Library, row.library_id) if row.library_id else None
            route = storage_route(settings, row.root_key)
            local = settings.import_destinations.get(row.root_key)
            if local is None:
                continue
            out.append({
                "destination": row.id, "kind": integration.kind, "url": integration.base_url,
                "secrets": integration.encrypted_secrets,
                "library": library.external_id if library else None,
                "backend_path": row.backend_path, "local": Path(local), "medium": row.medium,
                "staging": route.staging_root if route else None, "mode": row.mode,
                "workflow": row.workflow,
            })  # fmt: skip
        return out


async def check_all() -> int:
    from app.adapters.audiobookshelf import Audiobookshelf
    from app.adapters.grimmory import Grimmory
    from app.db.models import AuditEvent
    from app.importing.backend import verify_backend
    from app.security import decrypt_secrets

    done = 0
    for target in await _targets():
        try:
            secrets = decrypt_secrets(target["secrets"])
            factory = Grimmory if target["kind"] == "grimmory" else Audiobookshelf
            secret = secrets if target["kind"] == "grimmory" else secrets["token"]
            async with factory(target["url"], secret) as adapter:
                await verify_backend(
                    adapter, target["library"], target["backend_path"], target["local"],
                    target["medium"], staging_root=target["staging"], mode=target["mode"],
                    workflow=target["workflow"],
                )  # fmt: skip
            problem = None
        except Exception as error:  # noqa: BLE001 - the result is what we record
            problem = str(error) or type(error).__name__
        now = datetime.now(UTC)
        async with session_factory()() as db, db.begin():
            last = await db.scalar(
                select(AuditEvent)
                .where(AuditEvent.action == ACTION, AuditEvent.entity_id == target["destination"])
                .order_by(AuditEvent.created_at.desc())
                .limit(1)
            )
            if (
                last is None
                or current_name((last.detail or {}).get("problem")) != problem
                or last.created_at < now - REFRESH
            ):
                db.add(
                    AuditEvent(
                        actor_id=None,
                        action=ACTION,
                        entity_id=target["destination"],
                        detail={
                            "problem": problem,
                            "staging": str(target["staging"]),
                            "checked_at": now.isoformat(timespec="seconds"),
                        },
                    )
                )
            elif last is not None:
                last.detail = {
                    **(last.detail or {}),
                    "checked_at": now.isoformat(timespec="seconds"),
                }
        done += 1
    return done


async def latest(db, destination_id) -> dict | None:
    """The running BiblioHound's last live result for a destination (the replay reads it)."""
    from app.db.models import AuditEvent

    row = await db.scalar(
        select(AuditEvent)
        .where(AuditEvent.action == ACTION, AuditEvent.entity_id == destination_id)
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    )
    return dict(row.detail or {}) if row else None
