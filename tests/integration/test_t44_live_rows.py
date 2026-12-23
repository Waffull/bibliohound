# ruff: noqa: F811
"""T44, seeded in the states read from the live database."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select

from app.adapters.audiobookshelf import ABSItem
from app.db.models import (
    AcquisitionIntent,
    AcquisitionReason,
    AcquisitionTarget,
    AssetContains,
    AuditEvent,
    IdentityChange,
    Library,
    LibraryAsset,
    LibraryGrant,
    LibraryReadIssue,
    Operation,
    ProviderObject,
    User,
    Version,
    Work,
    WorkMetadataSource,
)
from app.domain import duplicate_books, quick_add
from app.domain.inventory import apply_item
from app.domain.library_review import explain
from app.domain.wanted_research import RESEARCHED, run_once, waiting_duplicates, waiting_twins
from app.domain.work_graph import canonical_work
from tests.integration.test_acquisition import body, catalog, request  # noqa: F401
from tests.integration.test_acquisition_selections import selection_route  # noqa: F401
from tests.integration.test_automatic_dispatch import authorized  # noqa: F401
from tests.integration.test_automatic_selection import source  # noqa: F401
from tests.integration.test_request_approvals import session_for
from tests.integration.test_wanted_research import research_on  # noqa: F401

pytestmark = pytest.mark.integration


def ebook(identifier, title, authors, **facts):
    path = f"{title}/book.epub"
    file = {"path": path, "size": 10, "format": "epub", "inode": "1", "modified": 1}
    return ABSItem(
        id=identifier,
        library_id="library",
        title=title,
        authors=authors,
        narrators=[],
        ebook=[file],
        full_ebook=True,
        **facts,
    )


async def seed_link(db, catalog, old, *, status, locked=False, work=True, language=None):
    """A library item exactly as an earlier sync left it."""
    library = await db.get(Library, catalog["library"])
    link = ProviderObject(
        provider=f"abs:{library.integration_id}",
        kind="item:ebook",
        external_id=old.id,
        match_status=status,
        manual_lock=locked,
    )
    book = version = None
    if work:
        book = Work(title=old.title, authors=old.authors, language=language, provisional=True)
        db.add(book)
        await db.flush()
        version = Version(
            work_id=book.id,
            medium="ebook",
            title=old.title,
            language=old.language,
            publication_year=old.year,
            identifiers=old.identifiers,
        )
        db.add(version)
        await db.flush()
        link.work_id, link.version_id = book.id, version.id
        link.snapshot = old.model_dump(mode="json")
    asset = LibraryAsset(
        library_id=library.id,
        external_id=old.id,
        medium="ebook",
        title=old.title,
        state="present",
        match_status="needs-review" if status == "needs-review" else status,
        version_id=version.id if version else None,
        metadata_snapshot=old.model_dump(mode="json"),
    )
    db.add_all([link, asset])
    await db.flush()
    return library, link, asset, book, version


async def sync(db, library, item):
    """One sync of one item. Library review's explanation must say beforehand what it does."""
    asset = await db.scalar(
        select(LibraryAsset).where(
            LibraryAsset.library_id == library.id, LibraryAsset.external_id == item.id
        )
    )
    asset.metadata_snapshot = item.model_dump(mode="json")
    await db.flush()
    reviewed = asset.match_status == "needs-review"
    leaves, why, then = await explain(db, asset) if reviewed else (None, "", "")
    await apply_item(db, library, item, 7, library.integration_id, {item.id}, kind="audiobookshelf")
    await db.flush()


async def test_a_locked_link_with_nothing_left_to_review_leaves_review(database, admin, catalog):
    item = ebook("a", "Commander in Chief", ["Mark Greaney"], language="en", year=2015)
    async with database() as db, db.begin():
        library, link, asset, book, _ = await seed_link(
            db, catalog, item, status="needs-review", locked=True
        )
        await sync(db, library, item)
        assert (asset.match_status, link.match_status) == ("manual", "manual")
        assert link.work_id == book.id and asset.full_content
        await sync(db, library, item)
        assert asset.match_status == "manual"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"language": None}, {"language": "en"}),
        ({"language": None, "year": 2008}, {"language": "en", "year": 2007}),
        ({"language": "de"}, {"language": "en"}),
        ({"year": 1741}, {"year": 2010, "identifiers": {"isbn": "9781440309526"}}),
        ({"identifiers": {"asin": "B00AAAAAAA"}}, {"identifiers": {"isbn": "9781440309526"}}),
        ({"abridged": None}, {"abridged": False}),
    ],
)
@pytest.mark.parametrize("locked", [False, True])
async def test_corrected_edition_details_stay_matched(
    database, admin, catalog, before, after, locked
):
    title, authors = "Shelves, Closets & Cabinets by Peter Jones", ["Peter Jones"]
    old, new = ebook("b", title, authors, **before), ebook("b", title, authors, **after)
    async with database() as db, db.begin():
        library, link, asset, book, version = await seed_link(
            db, catalog, old, status="needs-review", locked=locked
        )
        await sync(db, library, new)
        assert asset.match_status in {"matched", "manual"}
        assert link.work_id == book.id and asset.version_id == version.id
        if "language" in after:
            assert version.language == "en"
        if "year" in after:
            assert version.publication_year == after["year"]
        if "identifiers" in after:
            assert version.identifiers == after["identifiers"]
        await sync(db, library, new)
        assert asset.match_status in {"matched", "manual"}


@pytest.mark.parametrize("locked", [False, True])
async def test_another_title_and_author_still_goes_to_review(database, admin, catalog, locked):
    old = ebook("d", "Operation Barracuda", ["David Michaels"], language="de")
    new = ebook("d", "Checkmate", ["Someone Else"], language="en")
    async with database() as db, db.begin():
        library, link, asset, *_ = await seed_link(
            db, catalog, old, status="needs-review", locked=locked
        )
        for _ in range(2):
            await sync(db, library, new)
            assert asset.match_status == "needs-review" and not asset.full_content
            assert link.snapshot["title"] == "Operation Barracuda"


async def test_an_edition_shared_with_another_copy_is_not_rewritten(database, admin, catalog):
    old = ebook("s1", "Operation Barracuda", ["David Michaels"], language="de")
    async with database() as db, db.begin():
        library, link, asset, book, version = await seed_link(db, catalog, old, status="matched")
        db.add(
            LibraryAsset(
                library_id=library.id,
                external_id="s2",
                medium="ebook",
                title=old.title,
                state="present",
                version_id=version.id,
            )
        )
        await db.flush()
        await sync(
            db, library, ebook("s1", "Operation Barracuda", ["David Michaels"], language="en")
        )
        assert version.language == "de"
        assert asset.match_status == "matched" and asset.version_id != version.id
        assert (await db.get(Version, asset.version_id)).language == "en"


async def test_dismissed_items_stay_dismissed_after_a_sync(client, admin, database, catalog):
    item = ebook("c", "How to Make Workbenches", ["Unknown"], language=None)
    async with database() as db, db.begin():
        _, _, asset, *_ = await seed_link(
            db, catalog, item, status="unmatched", locked=True, work=False
        )
        asset.match_status = "needs-review"
        identifier = asset.id
    result = await client.post("/api/library/review/dismiss", json={"asset_ids": [str(identifier)]})
    assert result.status_code == 200 and result.json()["refused"] == 0, result.text
    changed = item.model_copy(update={"language": "en", "year": 2010})
    for current in (item, changed):
        async with database() as db, db.begin():
            await sync(db, await db.get(Library, catalog["library"]), current)
            asset = await db.get(LibraryAsset, identifier)
            assert asset.match_status == "no-catalog-match"


# --- one book, several records ------------------------------------------------------------


async def private(db, owner_id, title="The Infinite Extent", authors=("Terry Mancour",), **facts):
    work = Work(
        title=title,
        authors=list(authors),
        provisional=True,
        catalog_public=False,
        catalog_owner_id=owner_id,
        **facts,
    )
    db.add(work)
    await db.flush()
    return work


async def two_owners(client, admin, database, session, mode="ebook", **second):
    """The live case: one private record and one waiting request per owner, no redirect."""
    async with database() as db, db.begin():
        user = await db.scalar(select(User).where(User.username == "second_reader"))
        first = await private(db, UUID(admin["id"]))
        other = await private(db, user.id, **second)
        works = [first.id, other.id]
    ids = []
    for caller, work in zip((client, session), works, strict=True):
        saved = await request(caller, {"work_id": str(work), "specification": {"mode": mode}})
        ids.append(UUID(saved["request"]["id"]))
    return ids, works


PASSWORD = "a long family password"


@pytest.fixture
async def other(client, admin, catalog, database):
    created = await client.post(
        "/api/auth/users",
        json={
            "username": "second_reader",
            "display_name": "second_reader",
            "password": PASSWORD,
            "role": "member",
        },
    )
    assert created.status_code == 201, created.text
    async with database() as db, db.begin():
        db.add(LibraryGrant(library_id=catalog["library"], user_id=UUID(created.json()["id"])))
    session = await session_for("second_reader", PASSWORD)
    yield session
    await session.aclose()


async def test_two_records_of_one_book_are_one_request_group(client, admin, database, other):
    ids, _ = await two_owners(client, admin, database, other)
    async with database() as db:
        first, second = [await db.get(AcquisitionIntent, identifier) for identifier in ids]
        assert [row.id for row in await waiting_twins(db, first)] == [second.id]
        assert [row.id for row in await waiting_twins(db, second)] == [first.id]
        (found,) = await waiting_duplicates(db)
        assert found["records"] == 2 and len(found["requests"]) == 2
        assert found["searched"].startswith("once")
    cards = (await client.get("/api/requests", params={"active_only": True})).json()["items"]
    flagged = {card["id"]: card["also_waiting"] for card in cards if card["also_waiting"]}
    assert set(flagged) == {str(value) for value in ids}
    assert str(ids[1])[:8] in flagged[str(ids[0])][0]
    # Another member's request is never named to a member.
    mine = (await other.get("/api/requests")).json()["items"]
    assert [card["also_waiting"] for card in mine] == [[]]


@pytest.mark.parametrize(
    "second",
    [
        {"title": "The Infinite Extent (Spellmonger, #14)", "first": "(Spellmonger, #13)"},
        {"title": "The Infinite Extent: Part 2", "first": ""},
        {"title": "The Infinite Extent Collection", "first": ""},
        {"authors": ("Somebody Else",), "first": ""},
        {"language": "de", "first": "", "first_language": "en"},
    ],
)
async def test_different_books_are_not_joined(database, admin, second):
    second = dict(second)
    label, language = second.pop("first"), second.pop("first_language", None)
    async with database() as db, db.begin():
        owner = UUID(admin["id"])
        a = await private(db, owner, f"The Infinite Extent {label}".strip(), language=language)
        b = await private(db, owner, **second)
        assert [row.id for row in await duplicate_books.one_book(db, a, [b])] == []
        assert not any(
            a in group and b in group for group in await duplicate_books.duplicate_groups(db)
        )


async def test_one_search_and_one_download_serve_both_owners(
    client, admin, database, catalog, authorized, research_on, other
):
    ids, works = await two_owners(client, admin, database, other, "audio")
    started = await run_once()
    assert [value for value in started if value in ids] == [ids[0]]
    async with database() as db:
        searches = [
            row.payload["intent_id"]
            for row in await db.scalars(select(Operation).where(Operation.kind == quick_add.KIND))
        ]
        assert searches.count(str(ids[0])) == 1 and str(ids[1]) not in searches
        event = await db.scalar(
            select(AuditEvent).where(
                AuditEvent.entity_id == ids[1], AuditEvent.action == RESEARCHED
            )
        )
        assert event.detail["covered_by"] == str(ids[0])
    refused = await other.post(f"/api/requests/{ids[1]}/search")
    assert refused.status_code == 409 and "same download" in refused.json()["detail"]
    # The first request's download arrives in the library, under the first record.
    async with database() as db, db.begin():
        version = Version(work_id=works[0], medium="audio", title="The Infinite Extent")
        db.add(version)
        await db.flush()
        asset = LibraryAsset(
            library_id=catalog["library"],
            external_id="extent",
            version_id=version.id,
            medium="audio",
            state="present",
            full_content=True,
        )
        db.add(asset)
        await db.flush()
        db.add(AssetContains(asset_id=asset.id, work_id=works[0], verified=True))
    for session, identifier in ((client, ids[0]), (other, ids[1])):
        cards = (await session.get("/api/requests")).json()["items"]
        card = next(card for card in cards if card["id"] == str(identifier))
        assert card["targets"][0]["state"] == "satisfied", card


async def test_the_other_request_is_searched_when_the_first_ends(
    client, admin, database, authorized, research_on, other
):
    ids, _ = await two_owners(client, admin, database, other, "audio")
    await run_once()
    async with database() as db, db.begin():
        for row in await db.scalars(select(Operation).where(Operation.kind == quick_add.KIND)):
            row.status = "held"
        for event in await db.scalars(select(AuditEvent).where(AuditEvent.entity_id == ids[1])):
            await db.delete(event)
        second = await db.get(AcquisitionIntent, ids[1])
        assert await duplicate_books.covered_slots(db, second) == {}


async def test_a_list_reuses_the_owners_record_and_never_another_owners(database, admin, other):
    from app.domain.hardcover_subscriptions import catalog_match

    async with database() as db, db.begin():
        user = await db.scalar(select(User).where(User.username == "second_reader"))
        owner = await db.get(User, UUID(admin["id"]))
        record = {
            "external_id": "991",
            "title": "The Infinite Extent",
            "authors": ["Terry Mancour"],
            "isbn": None,
            "isbn13": None,
        }
        theirs = await private(db, user.id)
        own = await catalog_match(db, owner, record)
        # An administrator sees every record, but the other owner's stays theirs.
        assert own.id != theirs.id and own.catalog_owner_id == owner.id
        again = await catalog_match(db, owner, {**record, "external_id": "992"})
        assert again.id == own.id
        db.add(
            WorkMetadataSource(
                work_id=own.id,
                provider="hardcover",
                external_id="991",
                fetched_at=func.now(),
                accepted=True,
                snapshot={},
            )
        )
        await db.flush()
        # Hardcover itself lists another id: another book until someone says otherwise.
        third = await catalog_match(db, owner, {**record, "external_id": "993"})
        assert third.id != own.id


async def test_records_merge_only_where_nothing_private_is_shown(database, admin, catalog, other):
    async with database() as db, db.begin():
        user = await db.scalar(select(User).where(User.username == "second_reader"))
        day = datetime(2026, 1, 1, tzinfo=UTC)
        mine = await private(db, UUID(admin["id"]), created_at=day)
        theirs = await private(db, user.id, created_at=day + timedelta(days=1))
        duplicate = await private(db, user.id, created_at=day + timedelta(days=2))
        ids = {"mine": mine.id, "theirs": theirs.id, "duplicate": duplicate.id}
    merged = await duplicate_books.merge_duplicates()
    async with database() as db:
        works = {name: await db.get(Work, value) for name, value in ids.items()}
        # Two private records of different owners stay apart.
        assert works["mine"].redirect_to is None and works["theirs"].redirect_to is None
        # One user's own two become one.
        assert merged == [ids["duplicate"]]
        assert works["duplicate"].redirect_to == ids["theirs"]
        plan = await duplicate_books.merge_plan(db)
        reasons = {row["source"].id: row["why"] for row in plan}
        assert "another user's" in reasons[ids["theirs"]]
    # A copy in a library both can see leads, and takes in every private record.
    async with database() as db, db.begin():
        shelf = Work(
            title="The Infinite Extent",
            authors=["Terry Mancour"],
            provisional=True,
            catalog_public=False,
            metadata_fields={"origin": "audiobookshelf", "fields": {}},
        )
        db.add(shelf)
        await db.flush()
        asset = LibraryAsset(
            library_id=catalog["library"], external_id="x", medium="ebook", state="present"
        )
        db.add(asset)
        await db.flush()
        db.add(AssetContains(asset_id=asset.id, work_id=shelf.id, verified=True))
        lead = shelf.id
    merged = await duplicate_books.merge_duplicates()
    assert set(merged) == {ids["mine"], ids["theirs"]}
    async with database() as db, db.begin():
        for value in ids.values():
            assert (await canonical_work(db, value)).id == lead
        change = await db.scalar(
            select(IdentityChange).where(IdentityChange.entity_id == ids["mine"])
        )
        assert change is not None
        # Undone by hand: the record is kept apart and never merged again.
        from app.domain.work_merges import restore_merge

        await restore_merge(db, change)
    assert await duplicate_books.merge_duplicates() == []


async def test_a_box_set_and_a_hand_entered_book_are_never_merged(database, admin):
    async with database() as db, db.begin():
        owner = UUID(admin["id"])
        await private(db, owner, "Red Rising", ("Pierce Brown",))
        await private(db, owner, "Red Rising Trilogy", ("Pierce Brown",))
        await private(db, owner, "Golden Son", ("Pierce Brown",))
        await private(
            db,
            owner,
            "Golden Son",
            ("Pierce Brown",),
            metadata_fields={"fields": {"title": {"locked": True}}},
        )
    assert await duplicate_books.merge_duplicates() == []


# --- the administrator's menu -------------------------------------------------------------

LINES = ("pending", "waiting", "stuck", "review")
OTHERS = ("library", "downloading", "declined", "withdrawn")


async def test_every_menu_number_is_its_list_and_the_lines_add_up(
    client, admin, database, catalog, other
):
    async def reason(identifier, **values):
        async with database() as db, db.begin():
            for row in await db.scalars(
                select(AcquisitionReason).where(AcquisitionReason.intent_id == identifier)
            ):
                for name, value in values.items():
                    setattr(row, name, value)

    async def saved(title, mode="ebook", session=client):
        async with database() as db, db.begin():
            work = Work(title=title, authors=["Test Author"], catalog_public=True)
            db.add(work)
            await db.flush()
            identifier = work.id
        body = {"work_id": str(identifier), "specification": {"mode": mode}}
        return UUID((await request(session, body))["request"]["id"])

    async def operation(identifier, message, result=None):
        async with database() as db, db.begin():
            intent = await db.get(AcquisitionIntent, identifier)
            db.add(
                Operation(
                    owner_id=intent.owner_id,
                    kind="acquisition.auto-select",
                    idempotency_key=f"t44-{identifier}",
                    status="held",
                    message=message,
                    payload={
                        "command": {
                            "intent_id": str(identifier),
                            "slot": "ebook",
                            "result_id": result,
                        },
                        "decisions": [{"result_id": "x", "reasons": ["Another language"]}],
                    },
                )
            )

    expected = {name: set() for name in (*LINES, *OTHERS)}
    await saved("Never searched")
    pending = await saved("Waits for approval")
    await reason(pending, approval_status="pending")
    expected["pending"].add(str(pending))
    for title in ("Nothing qualified", "Nothing qualified for a member"):
        waiting = await saved(title, session=other if "member" in title else client)
        await operation(waiting, "No release qualified for automatic download")
        expected["waiting"].add(str(waiting))
    review = await saved("A release needs review")
    await operation(review, "Two releases are equally good", result="chosen")
    expected["review"].add(str(review))
    quota = await saved("Over the quota")
    async with database() as db, db.begin():
        target = await db.scalar(
            select(AcquisitionTarget).where(AcquisitionTarget.intent_id == quota)
        )
        target.quota_waiting, target.message = True, "Waiting for quota"
    expected["stuck"].add(str(quota))
    declined, withdrawn = await saved("Declined book"), await saved("Withdrawn book")
    await reason(declined, approval_status="declined")
    await reason(withdrawn, active=False)
    expected["declined"].add(str(declined))
    expected["withdrawn"].add(str(withdrawn))
    owned = await request(client, body(catalog, "ebook"))
    expected["library"].add(owned["request"]["id"])

    counts = (await client.get("/api/requests/counts")).json()

    async def listed(status):
        page = (await client.get("/api/requests", params={"status": status, "limit": 100})).json()
        assert page["total"] == len(page["items"]) == counts[status], status
        return {item["id"] for item in page["items"]}

    lists = {status: await listed(status) for status in (*LINES, *OTHERS)}
    assert lists == expected
    assert counts["attention"] == sum(counts[line] for line in LINES)
    assert await listed("attention") == set().union(*(lists[line] for line in LINES))
    assert sum(len(lists[line]) for line in LINES) == counts["attention"], "a card is in two lines"
    # Paging the shared list neither repeats nor drops a request.
    pages = [
        (
            await client.get(
                "/api/requests", params={"status": "attention", "limit": 2, "offset": n}
            )
        ).json()["items"]
        for n in range(0, counts["attention"], 2)
    ]
    assert len({card["id"] for page in pages for card in page}) == counts["attention"]
    # A member keeps the simple entry and cannot open the administrator's lists.
    theirs = (await other.get("/api/requests/counts")).json()
    assert theirs["sidebar_status"] == "downloading" and theirs["attention"] == 0
    for status in ("waiting", "stuck", "review", "attention"):
        assert (await other.get(f"/api/requests?status={status}")).status_code == 403


async def test_the_replay_reports_review_items_duplicates_and_counts(
    client, admin, database, catalog, other
):
    from fork.tools import replay_imports as replay

    same = ebook("a", "Commander in Chief", ["Mark Greaney"], language="en")
    unknown = ebook("c", "How to Make Workbenches", ["Unknown"])
    async with database() as db, db.begin():
        await seed_link(db, catalog, same, status="needs-review", locked=True)
        _, _, asset, *_ = await seed_link(
            db, catalog, unknown, status="unmatched", locked=True, work=False
        )
        asset.match_status = "needs-review"
    await two_owners(client, admin, database, other)
    async with database() as db:
        review = await replay.library_review_section(db)
        assert review[0] == "2 in review: 1 leave at the next sync, 1 stay"
        assert (
            review[1].startswith("leaves [Needs matching] 'Commander in Chief'")
            and "stays" in review[2]
        )
        merges = await replay.merges_section(db)
        assert merges[0] == "1 duplicate records: 0 merge, 1 stay apart"
        assert "another user's private record" in merges[1]
        counts = await replay.counts_section(db)
        assert counts[0] == "every count equals its list", counts


async def shelf_book(db, catalog, title, *, medium="ebook", folder=None, authors=("GWR",), **facts):
    """A record a library sync made for one of its items."""
    work = Work(title=title, authors=list(authors), provisional=True, catalog_public=True)
    db.add(work)
    await db.flush()
    asset = LibraryAsset(
        library_id=catalog["library"],
        external_id=f"{work.id}",
        medium=medium,
        title=title,
        state="present",
        metadata_snapshot={"title": title, "authors": list(authors), "path": folder, **facts},
    )
    db.add(asset)
    await db.flush()
    db.add(AssetContains(asset_id=asset.id, work_id=work.id, verified=True))
    await db.flush()
    return work


@pytest.mark.parametrize(
    "first, second, why",
    [
        # Grimmory passes on neither subtitle: only the folders tell the two parts apart.
        (
            {"folder": "/b/GWR 2018 Gamer's Edition Part 1"},
            {"folder": "/b/GWR 2018 Gamer's Edition Part 2"},
            "different part numbers",
        ),
        ({"folder": "/b/Gamer's Edition"}, {"folder": "/b/Amazing Animals"}, "different subtitles"),
        # Nothing tells them apart, and the library still shows two books.
        ({}, {}, "its own copy of each"),
        # One book as ebook and audiobook.
        ({}, {"medium": "audio"}, None),
    ],
)
async def test_two_library_books_of_one_title_are_not_merged(
    database, admin, catalog, first, second, why
):
    """T44.1: "Guinness World Records 2018" is several books of one library."""
    async with database() as db, db.begin():
        records = [
            await shelf_book(db, catalog, "Guinness World Records 2018", **facts)
            for facts in (first, second)
        ]
        ids = {record.id for record in records}
        plan = [row for row in await duplicate_books.merge_plan(db) if row["source"].id in ids]
        assert len(plan) == 1
        assert (why in plan[0]["why"]) if why else not plan[0]["why"], plan[0]["why"]
        assert await duplicate_books.wrong_merges(db) == []
    merged = await duplicate_books.merge_duplicates()
    assert bool(ids & set(merged)) == (why is None)
    if why is None:
        async with database() as db:
            assert await duplicate_books.wrong_merges(db) == []
        return
    # Merged by the build before: the replay names it, with the reason.
    async with database() as db, db.begin():
        source, lead = [await db.get(Work, record.id) for record in records]
        source.redirect_to = lead.id
        await db.flush()
        found = await duplicate_books.wrong_merges(db)
        assert [(row[0].id, row[1].id) for row in found] == [(source.id, lead.id)]
        assert why in found[0][2]


async def test_library_review_lines_share_no_item_and_add_up(
    client, admin, database, catalog, tmp_path
):
    """T44.1: Library review = Needs matching + Couldn't read fully + Missing details."""
    from fork.tools import replay_imports as replay

    async with database() as db, db.begin():
        for name, status, issues in (
            ("Unmatched", "needs-review", []),
            ("Unmatched, unread values", "needs-review", ["narrators"]),
            ("Matched, unread values", "matched", ["narrators"]),
        ):
            item = ebook(name, name, ["Someone"], language="en")
            _, _, asset, *_ = await seed_link(db, catalog, item, status=status)
            asset.read_issues = issues
        db.add(
            LibraryReadIssue(
                library_id=catalog["library"], external_id="r", title="Unread", reasons=["files"]
            )
        )
    summary = (await client.get("/api/library/review/summary")).json()
    numbers = [summary[key] for key in ("needs_matching", "read_issues", "details")]
    assert summary["total"] == sum(numbers) == 4 and all(numbers), summary
    async with database() as db:
        lines = await replay.counts_section(db)
        assert lines[0] == "every count equals its list", lines
        together = next(line for line in lines if line.startswith("Library review 4 = "))
        assert "Missing details" in together and together.endswith("ok")
    assert ", all from the shared list: ok" in replay.status_names_line(tmp_path)
    (tmp_path / "old.js").write_text('x("Needs review"),{"Needs review":"Stuck"}')
    assert "OUTSIDE the shared list: Needs review (old.js)" in replay.status_names_line(tmp_path)


async def test_messages_stored_under_the_old_name_are_shown_with_the_new_one(
    client, admin, database, tmp_path
):
    """An upgraded install: the text stays in its row, a person reads the current name."""
    from app.domain import plain_messages
    from tests.integration.test_wanted_research import replay_tool

    async with database() as db, db.begin():
        db.add(
            Operation(
                kind="organization.publish",
                status="held",
                owner_id=UUID(admin["id"]),
                idempotency_key="old-name",
                message="Dewarr cannot write to /mnt/Dewarr; restart Dewarr",
            )
        )
    [row] = (await client.get("/api/activity")).json()
    assert row["message"] == "BiblioHound cannot write to /mnt/Dewarr; restart BiblioHound"

    replay = replay_tool()
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<title>BiblioHound</title>")
    async with database() as db:
        assert await replay.old_name_section(db, tmp_path) == []
        (tmp_path / "assets/old.js").write_text('"Open Dewarr"')
        assert await replay.old_name_section(db, tmp_path) == ["web app: old.js"]
    async with database() as db, db.begin():
        assert await plain_messages.rewrite_stored(db) == 1
    async with database() as db:
        stored = await db.scalar(select(Operation.message))
        assert stored == "BiblioHound cannot write to /mnt/Dewarr; restart BiblioHound"
