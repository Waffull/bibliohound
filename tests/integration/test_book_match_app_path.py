"""Matcher fixtures through the app's own path: catalog rows -> match_context ->
release_verdict (what assess_release, automatic selection and the replay call)."""

from types import SimpleNamespace

import pytest

from app.db.models import Version, Work
from app.domain.book_identity import match_context, release_verdict

pytestmark = pytest.mark.integration

FEIST = ["Raymond E. Feist"]


def release(name):
    return SimpleNamespace(
        title=name, raw_title=name, authors=[], isbn=None, language=None, details={}
    )


async def add_work(db, title, authors=FEIST, version_title=None):
    work = Work(title=title, authors=authors, language="en", provisional=False)
    db.add(work)
    await db.flush()
    if version_title:
        db.add(Version(work_id=work.id, medium="audio", title=version_title, language="en"))
        await db.flush()
    return work


async def verdict_for(db, work, name):
    payload = {"title": work.title, "authors": work.authors, "language": work.language}
    payload["match_context"] = await match_context(db, work.id)
    return release_verdict(release(name), payload)


async def test_catalog_edition_title_and_siblings_reach_the_matcher(database):
    async with database() as db, db.begin():
        krondor = await add_work(db, "Krondor", version_title="Krondor: Tear of the Gods")
        lamut = await add_work(db, "Murder in LaMut")
        await add_work(db, "Honoured Enemy")
        await add_work(db, "Jimmy the Hand")
        for name in (
            "Feist Raymond E -Krondor Tear of the Gods",
            "Feist, Raymond E. - Riftwar Legacy 03 Krondor Tear Of The Gods",
        ):
            assert (await verdict_for(db, krondor, name)).accepted, name
        collection = (
            "The Complete Legends of the Riftwar Trilogy (Honoured Enemy, Book 1; "
            "Murder in Lamut, Book 2; Jimmy the Hand, Book 3) by Raymond E. Feist 2013"
        )
        assert not (await verdict_for(db, lamut, collection)).accepted
        assert (await verdict_for(db, lamut, "Raymond E. Feist - Murder in LaMut")).accepted


async def test_provider_series_name_before_the_title_is_a_series_label(database):
    """T35: 'Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk'; the
    series is known only from the provider's metadata, not a fetched catalog series."""
    from datetime import UTC, datetime

    from app.db.models import WorkMetadataSource

    async with database() as db, db.begin():
        talon = await add_work(db, "Talon of the Silver Hawk")
        await add_work(db, "Magician")
        db.add(
            WorkMetadataSource(
                work_id=talon.id,
                provider="hardcover",
                external_id="talon",
                snapshot={"series": [{"name": "Conclave of Shadows", "position": "1"}]},
                fetched_at=datetime.now(UTC),
            )
        )
        await db.flush()
        name = "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk"
        assert (await verdict_for(db, talon, name)).accepted


async def test_lost_rules_series_number_and_foreign_edition_through_the_app(database):
    """T36: a saved series without a position takes the provider's, so a
    contradicting number refuses; a foreign-language marker in the name refuses."""
    from datetime import UTC, datetime

    from app.db.models import WorkMetadataSource

    async with database() as db, db.begin():
        foxes = await add_work(db, "King of Foxes")
        db.add(
            WorkMetadataSource(
                work_id=foxes.id,
                provider="hardcover",
                external_id="foxes",
                snapshot={"series": [{"name": "Conclave of Shadows", "position": 2}]},
                fetched_at=datetime.now(UTC),
            )
        )
        await db.flush()
        payload = {"title": foxes.title, "authors": FEIST, "language": "en"}
        payload["series"] = [{"name": "Conclave of Shadows", "position": None}]
        payload["match_context"] = await match_context(db, foxes.id)
        wrong = release_verdict(
            release("Raymond E. Feist - Conclave Of Shadows - 1 - King of Foxes"), payload
        )
        assert not wrong.accepted and "series number" in wrong.reason
        right = "Raymond E. Feist - Conclave Of Shadows - 2 - King of Foxes"
        assert release_verdict(release(right), payload).accepted
        crown = await add_work(db, "A Crown Imperilled")
        german = "Raymond E. Feist - Ein Kronprinz in Gefahr - A Crown Imperilled German"
        verdict = await verdict_for(db, crown, german)
        assert not verdict.accepted and "language" in verdict.reason


async def test_series_facts_on_a_merged_record_and_other_books_places(database):
    """T37: series facts on a merged catalog record count (the request
    payload reads the whole family), and a number that is another book's place refuses."""
    from datetime import UTC, datetime

    from app.db.models import WorkMetadataSource

    async with database() as db, db.begin():
        talon = await add_work(db, "Talon of the Silver Hawk")
        merged = await add_work(db, "Talon of the Silver Hawk")
        merged.redirect_to = talon.id
        foxes = await add_work(db, "King of Foxes")
        for work, ext, pos in ((merged, "talon", "1"),):
            db.add(
                WorkMetadataSource(
                    work_id=work.id,
                    provider="hardcover",
                    external_id=ext,
                    snapshot={"series": [{"name": "Conclave of Shadows", "position": pos}]},
                    fetched_at=datetime.now(UTC),
                )
            )
        await db.flush()
        name = "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk"
        assert (await verdict_for(db, talon, name)).accepted
        wrong = await verdict_for(
            db, foxes, "Raymond E Feist - Conclave Of Shadows - 1 - King of Foxes"
        )
        assert not wrong.accepted and "series number" in wrong.reason, wrong.reason
        assert (await verdict_for(db, foxes, "Raymond E Feist - King of Foxes")).accepted


async def test_replay_regression_and_recent_request_sections_run(database):
    """T35: the replay's fix-list, baseline and recent-request sections on real rows."""
    from datetime import UTC, datetime, timedelta

    from tests.integration.test_single_file_acquisition import replay_imports

    replay = replay_imports()
    async with database() as db, db.begin():
        await add_work(db, "Krondor", version_title="Krondor: Tear of the Gods")
        rows = await replay.fixlist_section(db)
        assert len(rows) >= 133
        krondor = [r for r in rows if r["book"] == "Krondor" and r["path"] == "catalog"]
        assert krondor
        assert all(r["got"] == r["expected"] for r in rows if r["path"] == "fixture")
        rules = await replay.rules_section(db)
        assert len(rules) >= 9
        assert all(r["ok"] for r in rules), [r for r in rules if not r["ok"]]
        assert isinstance(
            await replay.recent_requests_section(db, datetime.now(UTC) - timedelta(days=2)), list
        )
        names = await replay.names_section(db)
        assert "baseline" in names and "changed" in names


async def test_collection_contents_come_from_book_lists_or_not_at_all(database):
    """T37 (item 6): a collection's books in order, from the providers' book records;
    a gap or two books in one place is "not determined", never a guess."""
    from datetime import UTC, datetime

    from app.db.models import WorkMetadataSource
    from app.domain import collection_books

    async with database() as db, db.begin():
        saga = await add_work(db, "The Darkwar Saga")
        books = []
        for pos, title in enumerate(["Flight of the Nighthawks", "Into a Dark Realm"], 1):
            book = await add_work(db, title)
            books.append(book.id)
            db.add(
                WorkMetadataSource(
                    work_id=book.id,
                    provider="hardcover",
                    external_id=f"darkwar-{pos}",
                    snapshot={"series": [{"name": "Darkwar Saga", "position": str(pos)}]},
                    fetched_at=datetime.now(UTC),
                )
            )
        await db.flush()
        assert collection_books.is_collection(saga)
        assert await collection_books.contents(db, None, saga) == books
        gap = await add_work(db, "Wrath of a Mad God")
        db.add(
            WorkMetadataSource(
                work_id=gap.id,
                provider="hardcover",
                external_id="darkwar-4",
                snapshot={"series": [{"name": "Darkwar Saga", "position": "4"}]},
                fetched_at=datetime.now(UTC),
            )
        )
        await db.flush()
        assert await collection_books.contents(db, None, saga) == []  # book 3 is missing
