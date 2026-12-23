"""T38: Grimmory's folder watcher stays on, so BiblioHound stages
outside a Grimmory library, beside it on the same share, and moves each finished book in
with one rename. Routes saved with staging inside such a library are moved by BiblioHound.

Example: with one filesystem mounted at /data, /data/books and /data/books/ebooks share a
device, so /data/books/.book-search-staging (beside the library) allows an atomic rename
into /data/books/ebooks. Grimmory mounts only the ebooks folder, so it never sees it.
"""

import asyncio
import json
import logging
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select

from app.config import ImportStorageRoute, get_settings
from app.importing.layout import overlaps

logger = logging.getLogger(__name__)
UNFINISHED = ("queued", "publishing", "awaiting-library", "awaiting-review", "needs-link", "held",
              "cancelling", "cancel-held")  # library_folders.UNFINISHED_IMPORTS  # fmt: skip


@dataclass
class Access:
    """T40: who judges whether BiblioHound can write a folder.

    In the live build it is this process (``os.access``). The replay runs with
    ``--volumes-from dewarr:ro`` and another user, so its own view says nothing about the
    live build: it is given the live container's mounts (``docker inspect`` ``.Mounts``:
    destination and RW flag) and PUID/PGID, and judges by the live mount's RW flag plus
    the folder's owner and mode as stat shows them (the same NFS inode either way).
    What it cannot know it reports as unknown, with the reason; never as NO MOVE."""

    live: bool = True
    mounts: list[tuple[Path, bool]] = field(default_factory=list)
    uid: int | None = None
    gid: int | None = None
    missing: str = ""

    @classmethod
    def from_replay_env(cls, env=os.environ) -> "Access":
        missing = []
        mounts: list[tuple[Path, bool]] = []
        try:
            for mount in json.loads(env.get("REPLAY_LIVE_MOUNTS") or "null") or []:
                mounts.append((Path(mount["Destination"]), bool(mount.get("RW"))))
        except (ValueError, TypeError, KeyError):
            missing.append("REPLAY_LIVE_MOUNTS is not docker inspect's .Mounts JSON")
            mounts = []
        if not mounts and not missing:
            missing.append("the live container's mounts were not given (REPLAY_LIVE_MOUNTS)")
        ids = dict(
            part.split("=", 1) for part in (env.get("REPLAY_LIVE_IDS") or "").split() if "=" in part
        )
        try:
            uid, gid = int(ids["PUID"]), int(ids["PGID"])
        except (KeyError, ValueError):
            # The image's defaults when the live container sets neither (Dockerfile).
            uid = gid = None
            missing.append("the live PUID/PGID were not given (REPLAY_LIVE_IDS)")
        return cls(live=False, mounts=mounts, uid=uid, gid=gid, missing="; ".join(missing))

    def writable(self, path: Path) -> tuple[bool | None, str]:
        """(True/False/None for unknown, why)."""
        if self.live:
            ok = os.access(path, os.W_OK | os.X_OK)
            return ok, (
                "BiblioHound can write there" if ok else f"BiblioHound cannot write in {path}"
            )
        points = [(point, rw) for point, rw in self.mounts if Path(path).is_relative_to(point)]
        if not points:
            return None, self.missing or f"{path} is on no mount of the live container"
        point, rw = max(points, key=lambda item: len(item[0].parts))
        if not rw:
            return False, f"the live container mounts {point} read-only"
        if self.uid is None:
            return None, f"{point} is read-write in the live container, but {self.missing}"
        try:
            info = os.stat(path)
        except OSError as error:
            return None, f"cannot read {path}'s owner and mode from here ({error.strerror})"
        if self.uid == info.st_uid:
            need, who = stat.S_IWUSR | stat.S_IXUSR, "owner"
        elif self.gid == info.st_gid:
            need, who = stat.S_IWGRP | stat.S_IXGRP, "group"
        else:
            need, who = stat.S_IWOTH | stat.S_IXOTH, "others"
        mode = stat.filemode(info.st_mode)
        facts = (
            f"{path} is {info.st_uid}:{info.st_gid} {mode}, live BiblioHound runs as "
            f"{self.uid}:{self.gid} ({who}), {point} read-write in the live container"
        )
        if info.st_mode & need != need:
            return False, facts
        return True, facts + " (ACLs and NFS export options are not visible here)"

    def can_write(self, path: Path) -> bool:
        """For choosing the folder: only a known "no" counts as not writable."""
        return self.writable(path)[0] is not False


async def destination_integration(db, row):
    """T39: the destination's library app. A library-workflow destination
    may store no integration of its own; its library names it (``Library.integration_id``)."""
    from app.db.models import Integration, Library

    integration_id = row.integration_id
    if integration_id is None and row.library_id is not None:
        library = await db.get(Library, row.library_id)
        integration_id = library.integration_id if library else None
    return await db.get(Integration, integration_id) if integration_id else None


async def plans(db, access: Access | None = None) -> list[dict]:
    """Every Grimmory library route whose staging is inside the library: what BiblioHound does.
    Read-only (the replay prints it, judging writability as the live build: ``access``)."""
    from app.db.models import ImportDestination, ImportEntry
    from app.importing.destinations import choose_staging
    from app.importing.storage import storage_route, storage_settings

    settings = await storage_settings(db)
    out = []
    for row in await db.scalars(
        select(ImportDestination).where(
            ImportDestination.deleted_at.is_(None), ImportDestination.workflow == "library"
        )
    ):
        integration = await destination_integration(db, row)
        if integration is None or integration.kind != "grimmory":
            continue
        local = settings.import_destinations.get(row.root_key)
        route = storage_route(settings, row.root_key)
        if local is None or route is None or not overlaps(local, route.staging_root):
            continue
        watcher = ((row.probe or {}).get("backend") or {}).get("watcher_enabled")
        plan = {
            "root_key": row.root_key,
            "library": str(local),
            "staging": str(route.staging_root),
            "journal": str(route.journal_root) if route.journal_root else None,
            # T39: shown for the record only; the watcher stays on, so a stored
            # "off" never keeps staging inside.
            "watcher (stored)": "off" if watcher is False else "on",
        }
        if get_settings().import_staging_root:
            plan["action"] = (
                "blocked: BOOK_IMPORT_STAGING_ROOT fixes staging inside the library; "
                "remove it from BiblioHound's environment"
            )
        else:
            access = access or Access()
            target = await asyncio.to_thread(
                choose_staging, local, None, None, writable=access.can_write
            )
            staged = await db.scalar(
                select(func.count())
                .select_from(ImportEntry)
                .where(
                    ImportEntry.state.in_(UNFINISHED),
                    ImportEntry.specification["staging_root"].astext == str(route.staging_root),
                    (ImportEntry.receipt.is_not(None)) | (ImportEntry.published_at.is_not(None)),
                )
            )
            plan["target"] = str(target)
            if overlaps(local, target):
                plan["action"] = "blocked: no writable folder beside the library on the same mount"
            elif staged:
                plan["action"] = (
                    f"wait: {staged} import(s) already staged files there; they finish first"
                )
            else:
                plan["action"] = f"move staging to {target}"
        out.append(plan)
    return out


async def repair(db) -> int:
    """Move each planned route (scheduler pass). Imports that staged nothing yet follow the
    new route (``execution.current_staging``); the old route is kept as retired so recovery
    still reads any journal there; the old folder is removed only when empty."""
    from app.db.models import AuditEvent, ImportStorageSettings
    from app.importing.destinations import check_library_route
    from app.importing.naming import fingerprint
    from app.importing.storage import storage_route, storage_settings

    moved = 0
    for plan in await plans(db):
        if not plan.get("action", "").startswith("move staging"):
            continue
        settings = await storage_settings(db)
        old = storage_route(settings, plan["root_key"])
        target = Path(plan["target"])
        try:
            await asyncio.to_thread(
                check_library_route, Path(plan["library"]), target, [],
                journal_root=old.journal_root,
            )  # fmt: skip
        except Exception as error:  # noqa: BLE001 - report, keep the old route
            logger.warning("Staging for %s stays put: %s", plan["library"], error)
            continue
        storage = await db.get(ImportStorageSettings, 1, with_for_update=True)
        routes = dict(storage.storage_routes or {})
        retired = old.model_dump(mode="json")
        routes["retired-" + fingerprint(retired)[:24]] = retired
        routes[plan["root_key"]] = ImportStorageRoute(
            staging_root=target, journal_root=old.journal_root
        ).model_dump(mode="json")
        storage.storage_routes = routes
        db.add(
            AuditEvent(
                actor_id=None,
                action="organization.staging.moved",
                detail={"library": plan["library"], "from": plan["staging"], "to": str(target)},
            )
        )
        await db.flush()
        try:
            os.rmdir(plan["staging"])  # only when empty: never removes a file
        except OSError:
            pass
        logger.info("Staging for %s moved from %s to %s", plan["library"], plan["staging"], target)
        await reverify(db, plan["root_key"])
        moved += 1
    return moved


STAGING_HOLD = ("%staging folder%inside%Grimmory library%", "%watcher%")


async def staging_holds(db) -> list:
    """Held imports whose hold is "staging inside the Grimmory library" (any build's text)
    for a destination whose current route now stages outside the library."""
    from sqlalchemy import or_

    from app.db.models import ImportDestination, ImportEntry
    from app.importing.storage import storage_route, storage_settings

    settings = await storage_settings(db)
    rows = await db.execute(
        select(ImportEntry, ImportDestination)
        .join(ImportDestination, ImportDestination.id == ImportEntry.destination_id)
        .where(
            ImportEntry.state.in_(("held", "awaiting-library")),
            or_(*(ImportEntry.message.ilike(p) for p in STAGING_HOLD)),
        )
        .order_by(ImportEntry.id)
        .limit(200)
    )
    out = []
    for entry, destination in rows:
        local = settings.import_destinations.get(destination.root_key)
        route = storage_route(settings, destination.root_key)
        out.append((entry, bool(local and route and not overlaps(local, route.staging_root))))
    return out


async def reverify(db, root_key) -> bool:
    """T41: after BiblioHound moves staging itself, the library
    route is verified again automatically, as the administrator who approved automatic
    import (the same probe as Verify). When it passes, the approval carries over to the
    new route and the imports held for the route are retried. No admin step."""
    from app.db.models import AuditEvent, AutomaticImportPolicy, ImportDestination, User
    from app.jobs.queue import enqueue

    destination = await db.scalar(
        select(ImportDestination).where(
            ImportDestination.root_key == root_key, ImportDestination.deleted_at.is_(None)
        )
    )
    policy = (
        await db.scalar(
            select(AutomaticImportPolicy).where(
                AutomaticImportPolicy.destination_id == destination.id
            )
        )
        if destination
        else None
    )
    approver = await db.get(User, policy.approved_by) if policy and policy.enabled else None
    if not approver or not approver.active or approver.role != "admin":
        logger.info("Staging moved for %s; no automatic import to re-verify", root_key)
        return False
    await enqueue(db, "organization.verify-download-routes", user_id=str(approver.id))
    db.add(
        AuditEvent(
            actor_id=None,
            action="organization.staging.reverify",
            detail={"destination_id": str(destination.id), "as": str(approver.id)},
        )
    )
    return True


async def release_holds(db) -> int:
    """T39: once staging is beside the library, the imports held only for
    staging inside it are retried (the admin's retry; the import step re-checks live)."""
    from app.importing.entry_holds import after_entry_retry, requeue

    released = 0
    for entry, outside in await staging_holds(db):
        if not outside:
            continue
        if reason := await requeue(
            db, entry, "Staging moved beside the library; import retried", staging_moved=True
        ):
            logger.info("Staging hold %s not retried: %s", entry.id, reason)
            continue
        released += 1
        await db.flush()
        await after_entry_retry(db, entry.run_id)  # the request follows its import
    await db.flush()
    return released


async def repair_and_release(db) -> int:
    """Scheduler pass: move staging, then retry the imports held for the route once the
    route is verified and approved again (T41: ``route_holds``; staging alone is not
    enough, the publication step checks the approval)."""
    from app.domain import collection_books, route_requests
    from app.importing import route_holds

    moved = await repair(db) + await route_holds.release(db, codes=route_holds.SCHEDULED)
    # T42: split collections close; route-paused requests search.
    await collection_books.close_split(db)
    return moved + await route_requests.release(db)


def predict_move(plan: dict, access: Access | None = None) -> tuple[str, str]:
    """Read-only: whether ``repair`` can move this route: "MOVE", "NO MOVE" or "UNKNOWN",
    and why (the same mount and filesystem checks ``check_library_route`` makes, without
    creating the folder; writability judged as the live build, see ``Access``)."""
    from app.importing.destinations import _device, _mount_point, filesystem_mounts

    access = access or Access()
    if not plan.get("action", "").startswith("move staging"):
        return "NO MOVE", plan.get("action", "no move")
    local, target = Path(plan["library"]), Path(plan["target"])
    try:
        mounts = filesystem_mounts()
        if _mount_point(local, mounts) != _mount_point(target.parent, mounts):
            return "NO MOVE", f"{target.parent} is on another mount than {local}"
        if _device(target.parent) != _device(local):
            return "NO MOVE", f"{target.parent} is on another filesystem than {local}"
    except Exception as error:  # noqa: BLE001 - the replay may not see the share
        return "UNKNOWN", f"cannot check from here ({type(error).__name__}: {error})"
    ok, why = access.writable(target.parent)
    if ok is None:
        return "UNKNOWN", why
    if not ok:
        return "NO MOVE", why
    return "MOVE", f"moves to {target} (same mount and filesystem; {why})"
