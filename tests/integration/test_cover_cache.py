import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.db.models import ProviderBudget, ProviderCache
from app.importing.covers import CoverError, CoverMissing

pytestmark = pytest.mark.integration
URL = "https://i.gr-assets.com/books/123.jpg"


async def test_cover_is_durable_and_browser_cacheable(client, admin, database, monkeypatch):
    from app.domain import cover_cache

    calls = []

    async def fetch(url):
        calls.append(url)
        return b"normalized-jpeg"

    monkeypatch.setattr(cover_cache, "fetch_cover", fetch)
    for source in ("fill", "memory", "database"):
        if source == "database":
            from app.domain.image_memory import image_memory

            image_memory.cache_clear()  # Simulate a restarted API process.
        response = await client.get("/api/catalog/cover-image", params={"url": URL})
        assert response.status_code == 200
        assert response.content == b"normalized-jpeg"
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "private, max-age=86400"
        assert response.headers["x-cover-cache"] == source
        assert "app;dur=" in response.headers["server-timing"]
    unchanged = await client.get(
        "/api/catalog/cover-image",
        params={"url": URL},
        headers={"If-None-Match": response.headers["etag"]},
    )
    assert unchanged.status_code == 304 and not unchanged.content
    assert unchanged.headers["x-cover-cache"] == "memory"
    assert calls == [URL]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(ProviderCache)) == 1


async def test_failed_cover_is_retried_not_saved(client, admin, database, monkeypatch):
    from app.domain import cover_cache

    async def fail(url):
        raise CoverError("Temporary outage")

    monkeypatch.setattr(cover_cache, "fetch_cover", fail)
    response = await client.get("/api/catalog/cover-image", params={"url": URL})
    # Item 13: never a 404 (CrowdSec counts those); a transient miss is not cached anywhere.
    assert response.status_code == 204 and not response.content
    assert response.headers["cache-control"] == "no-store"
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(ProviderCache)) == 0

    async def recover(url):
        return b"recovered-jpeg"

    monkeypatch.setattr(cover_cache, "fetch_cover", recover)
    assert (await client.get("/api/catalog/cover-image", params={"url": URL})).status_code == 200
    assert (
        await client.get("/api/catalog/cover-image", params={"url": "https://localhost/x"})
    ).status_code == 422


async def test_expired_cover_refresh_releases_database_during_network_io(database, monkeypatch):
    from app.domain.cover_cache import cached_cover

    async with database() as db:

        async def first(url):
            assert not db.in_transaction()
            return b"old-image"

        monkeypatch.setattr("app.domain.cover_cache.fetch_cover", first)
        await cached_cover(db, URL)
        row = await db.scalar(select(ProviderCache))
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()

        from app.domain.image_memory import image_memory

        image_memory.cache_clear()  # Expire the process cache along with the fixture row.

        async def refreshed(url):
            assert not db.in_transaction()
            return b"new-image"

        monkeypatch.setattr("app.domain.cover_cache.fetch_cover", refreshed)
        assert (await cached_cover(db, URL)).body == b"new-image"
        assert await db.scalar(select(func.count()).select_from(ProviderCache)) == 1
        assert await db.scalar(select(func.count()).select_from(ProviderBudget)) == 0


async def test_concurrent_cover_requests_share_one_fetch(database, monkeypatch):
    from app.domain.cover_cache import cached_cover

    calls = []

    async def fetch(url):
        calls.append(url)
        await asyncio.sleep(0.05)
        return b"shared-image"

    async def request():
        async with database() as db:
            return (await cached_cover(db, URL)).body

    monkeypatch.setattr("app.domain.cover_cache.fetch_cover", fetch)
    assert await asyncio.gather(*(request() for _ in range(6))) == [b"shared-image"] * 6
    assert calls == [URL]


async def test_thumbnail_variants_share_original_and_keep_export_resolution(
    client, admin, monkeypatch
):
    import io

    from PIL import Image

    from tests.media_fixtures import cover_bytes

    calls = []

    async def fetch(url):
        calls.append(url)
        return cover_bytes(size=(800, 1200), format="JPEG")

    monkeypatch.setattr("app.domain.cover_cache.fetch_cover", fetch)
    for size in (320, 640, 1200, 320):
        response = await client.get("/api/catalog/cover-image", params={"url": URL, "size": size})
        assert response.status_code == 200, response.text
        with Image.open(io.BytesIO(response.content)) as image:
            assert image.height == size
            assert not image.getexif()
    assert calls == [URL]
    assert (
        await client.get("/api/catalog/cover-image", params={"url": URL, "size": 999})
    ).status_code == 422


@pytest.mark.parametrize("size", [None, 320, 640])
async def test_a_missing_cover_is_204_and_not_asked_for_again(
    client, admin, database, monkeypatch, size
):
    """Item 13 (2026-12-16): a cover the service does not have answers 204, never 404,
    and is remembered for a few minutes so a page of missing covers is one request each."""
    from app.domain import cover_cache

    calls = []

    async def missing(url):
        calls.append(url)
        raise CoverMissing("The cover service has no image at this address")

    monkeypatch.setattr(cover_cache, "fetch_cover", missing)
    params = {"url": URL} | ({"size": size} if size else {})
    for _ in range(3):
        response = await client.get("/api/catalog/cover-image", params=params)
        assert response.status_code == 204 and not response.content
        assert response.headers["cache-control"] == "private, max-age=3600"
    assert calls == [URL]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(ProviderCache)) == 0


async def test_browsing_a_page_of_missing_covers_sends_no_client_errors(client, admin, monkeypatch):
    """A catalog page whose covers are all missing, as the web app requests them (thumbnail
    1x and 2x, then the original) yields zero 4xx responses."""
    from app.domain import cover_cache

    async def missing(url):
        raise CoverMissing("The cover service has no image at this address")

    monkeypatch.setattr(cover_cache, "fetch_cover", missing)
    statuses = []
    for number in range(20):
        url = f"https://covers.openlibrary.org/b/id/{number}-L.jpg"
        for size in (320, 640, 1200):
            response = await client.get(
                "/api/catalog/cover-image", params={"url": url, "size": size}
            )
            statuses.append(response.status_code)
    assert statuses and all(status == 204 for status in statuses), statuses
