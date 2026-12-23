# ruff: noqa: F811
"""T43: library matching, admin actions, counts."""

import pytest

from app.adapters.audiobookshelf import ABSItem
from app.db.models import Library, LibraryAsset, ProviderObject, Work
from app.domain.identity import resolve_abs_work, work_key
from tests.integration.test_acquisition import body, catalog, request  # noqa: F401

pytestmark = pytest.mark.integration


def shelf(external_id, title, authors):
    return ABSItem(id=external_id, library_id="library", title=title, authors=authors, narrators=[])


@pytest.mark.parametrize(
    ("title", "authors", "catalog_title", "catalog_authors"),
    [
        ("Commander in Chief", ["Tom Clancy", "Mark Greaney"],
         "Commander in Chief", ["Mark Greaney"]),
        ("Operation Barracuda", ["Tom Clancy", "David Michaels"],
         "Operation Barracuda", ["Tom Clancy"]),
        ("Dungeon Crawler Carl: A LitRPG/Gamelit Adventure", ["Matt Dinniman"],
         "Dungeon Crawler Carl", ["Matt Dinniman"]),
    ],
)  # fmt: skip
async def test_library_items_match_by_the_release_rules(
    database, title, authors, catalog_title, catalog_authors
):
    async with database() as db, db.begin():
        book = Work(
            title=catalog_title,
            authors=catalog_authors,
            provisional=False,
            catalog_public=True,
            match_key=work_key(catalog_title, catalog_authors),
        )
        link = ProviderObject(provider="abs:test", kind="item:audio", external_id="t43")
        db.add_all([book, link])
        await db.flush()
        work = await resolve_abs_work(db, shelf("t43", title, authors), link)
        assert work.id == book.id and link.match_status == "matched"


async def test_counts_equal_their_lists_and_bulk_remove(client, admin, catalog):
    saved = (await request(client, body(catalog, "audio")))["request"]
    counts = (await client.get("/api/requests/counts")).json()
    for status in ("pending", "downloading", "review", "attention"):
        listed = (await client.get("/api/requests", params={"status": status})).json()
        assert listed["total"] == counts[status] == len(listed["items"]), status
    assert counts["active"] == counts[counts["sidebar_status"]]
    done = await client.post(
        "/api/requests/bulk",
        json={"action": "remove", "request_ids": [saved["id"], saved["id"]]},
    )
    assert done.status_code == 200, done.text
    assert done.json()["done"] == 1 and done.json()["items"][0]["message"] == "request removed"
    again = (
        await client.post(
            "/api/requests/bulk", json={"action": "remove", "request_ids": [saved["id"]]}
        )
    ).json()
    assert (
        again["refused"] == 1
        and again["items"][0]["message"] == "This request is already withdrawn"
    )
    nothing = (
        await client.post(
            "/api/requests/bulk", json={"action": "approve", "request_ids": [saved["id"]]}
        )
    ).json()
    assert nothing["items"][0]["message"] == "This request is not waiting for approval"


async def test_no_catalog_match_leaves_library_review(client, admin, catalog, database):
    async with database() as db, db.begin():
        asset = await db.get(LibraryAsset, catalog["asset"])
        asset.match_status = "needs-review"
        db.add(
            ProviderObject(
                provider=f"abs:{(await db.get(Library, asset.library_id)).integration_id}",
                kind=f"item:{asset.medium}",
                external_id=asset.external_id,
            )
        )
        asset.metadata_snapshot = shelf(asset.medium, "Guinness Part 3", ["Various"]).model_dump(
            mode="json"
        )
    before = (await client.get("/api/library/review/summary")).json()
    result = await client.post(
        "/api/library/review/dismiss", json={"asset_ids": [str(catalog["asset"])]}
    )
    assert result.status_code == 200, result.text
    assert result.json()["refused"] == 0, result.text
    async with database() as db:
        asset = await db.get(LibraryAsset, catalog["asset"])
        assert asset.match_status == "no-catalog-match"
    after = (await client.get("/api/library/review/summary")).json()
    assert after != before
