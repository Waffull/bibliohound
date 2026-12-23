"""Copies BiblioHound imported itself (T16-1, 2026-12-17).

Live: every book BiblioHound imported into Grimmory and the library confirmed
was later marked "needs review" by the library scan, because Grimmory changed the copy's
metadata after the import (year, identifiers). A copy marked for review counts as
nothing: the requests behind it went back to "wanted", kept their reservations, and a
second download of the same edition stopped at the import step behind the first one.

BiblioHound's own confirmed import is stronger evidence of what the copy is than the
metadata the library shows: while the files BiblioHound published are still where it put
them, the copy keeps its match, and the library's metadata becomes the new baseline.
If the files moved or were replaced, the copy goes to review as before.
"""

from pathlib import PurePosixPath

from sqlalchemy import select

from app.db.models import ImportDestination, ImportEntry, Library, LibraryAsset


async def confirmed_import(db, asset_id, version_id):
    """The latest confirmed import that produced this library copy of this edition."""
    return await db.scalar(
        select(ImportEntry)
        .where(
            ImportEntry.asset_id == asset_id,
            ImportEntry.state == "confirmed",
            ImportEntry.version_id == version_id,
        )
        .order_by(ImportEntry.confirmed_at.desc(), ImportEntry.id)
        .limit(1)
    )


def published_paths(entry) -> set[str]:
    """Where that import put its media files, as the library reports paths."""
    from app.importing.execution import PublicationError, _published_folder, published_sizes
    from app.importing.publication import PublicationSpec

    try:
        spec = PublicationSpec.model_validate(entry.specification)
        folder = PurePosixPath(_published_folder(entry))
        return {str(folder / name) for name in published_sizes(spec, entry.receipt)}
    except (PublicationError, KeyError, TypeError, ValueError):
        return set()


def kept(expected: set[str], observed: set[str]) -> set[str]:
    return expected if expected and expected <= observed else set()


async def still_imported(db, asset, link, item) -> set[str]:
    """The published media paths of the confirmed import this copy came from, when every
    one of them is still in the library item; otherwise an empty set."""
    from app.importing.execution import _media_files

    if asset is None or link is None or not link.manual_lock or not link.version_id:
        return set()
    entry = await confirmed_import(db, asset.id, link.version_id)
    if entry is None:
        return set()
    return kept(published_paths(entry), {str(file.path) for file in _media_files(item)})


async def already_in_library(db, entry) -> str | None:
    """The library name when another import already put this entry's edition there and the
    copy is present; None otherwise."""
    destination = await db.get(ImportDestination, entry.destination_id)
    if destination is None:
        return None
    other = ImportEntry.__table__.alias("other")
    query = (
        select(Library.name)
        .select_from(other)
        .join(LibraryAsset, LibraryAsset.id == other.c.asset_id)
        .join(Library, Library.id == LibraryAsset.library_id)
        .where(
            other.c.id != entry.id,
            other.c.state == "confirmed",
            other.c.version_id == entry.version_id,
            LibraryAsset.version_id == entry.version_id,
            LibraryAsset.state == "present",
            Library.accessible.is_(True),
        )
        .limit(1)
    )
    if destination.library_id:
        query = query.where(Library.id == destination.library_id)
    else:
        query = query.where(Library.integration_id == destination.integration_id)
    return await db.scalar(query)
