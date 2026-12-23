"""T39: series facts from Hardcover, Audible and Wikidata, offline."""

import asyncio
from xml.etree import ElementTree

from app.adapters.contracts import AdapterError, FailureKind
from app.domain import series_sources as ss
from app.importing.inspection import epub_series


def run(coro):
    return asyncio.run(coro)


AUDIBLE = {
    "products": [
        {
            "asin": "B000000001",
            "title": "Ember Road",
            "subtitle": "A Tale of the Lantern Wardens",
            "authors": [{"name": "Mara Quill"}],
            "series": [{"asin": "S1", "title": "The Lantern Wardens", "sequence": "2"}],
        },
        {
            "asin": "B000000002",
            "title": "Glass Harbour",
            "authors": [{"name": "Mara Quill"}],
            "series": [{"asin": "S1", "title": "The Lantern Wardens", "sequence": "1"}],
        },
        {
            "asin": "B000000003",
            "title": "Ember Road",
            "authors": [{"name": "Someone Else"}],
            "series": [{"asin": "S9", "title": "Other Roads", "sequence": "7"}],
        },
    ]
}
WIKIDATA = {
    "results": {
        "bindings": [
            {
                "item": {"value": "http://www.wikidata.org/entity/Q1"},
                "label": {"value": "Ember Road"},
                "seriesLabel": {"value": "The Lantern Wardens"},
                "ordinal": {"value": "2"},
            },
        ]
    }
}


def fake(value=None, error=None, calls=None):
    async def request(method, path, *, params=None, json=None):
        if calls is not None:
            calls.append(path)
        if error:
            raise error
        return value

    return request


def test_audible_gives_series_position_full_title_and_members():
    result = run(ss.audible(fake(AUDIBLE), "Ember Road", ["Mara Quill"]))
    assert result["status"] == "found"
    assert result["series"] == [["The Lantern Wardens", "2"]]  # the other author's is ignored
    assert result["title"] == "Ember Road: A Tale of the Lantern Wardens"
    assert result["members"]["The Lantern Wardens"]["1"] == "Glass Harbour"


# T40: invented books. "Harbour" is a short title shared by several
# works of the author; only the full title identifies the requested one.
SHARED = {
    "products": [
        {"asin": "B1", "title": "Harbour", "subtitle": "The Salt Road",
         "authors": [{"name": "Mara Quill"}],
         "series": [{"asin": "S", "title": "Harbour Saga", "sequence": "1"}]},
        {"asin": "B2", "title": "Harbour", "subtitle": "The Glass Tide",
         "authors": [{"name": "Mara Quill"}],
         "series": [{"asin": "S", "title": "Harbour Saga", "sequence": "3"}]},
        {"asin": "B3", "title": "Harbour Saga: The Complete Trilogy",
         "authors": [{"name": "Mara Quill"}],
         "series": [{"asin": "S", "title": "Harbour Saga", "sequence": "1"}]},
        {"asin": "B4", "title": "Port des sels", "language": "french",
         "authors": [{"name": "Mara Quill"}],
         "series": [{"asin": "S", "title": "Harbour Saga", "sequence": "2"}]},
    ]
}  # fmt: skip


def test_short_title_shared_by_several_works_stores_nothing():
    result = run(ss.audible(fake(SHARED), ss.Query("Harbour", ["Mara Quill"])))
    assert result["status"] == "ambiguous" and "series" not in result


def test_full_title_identifies_the_book_and_tables_skip_collections_and_translations():
    q = ss.Query("Harbour", ["Mara Quill"], full_titles=["Harbour: The Glass Tide"])
    result = run(ss.audible(fake(SHARED), q))
    assert result["series"] == [["Harbour Saga", "3"]]
    table = result["members"]["Harbour Saga"]
    assert "2" not in table  # only a French edition sits at 2
    assert all("Complete" not in t for t in table.values())


def test_same_title_needs_the_subtitle_when_the_catalog_has_one():
    q = ss.Query("Harbour", ["Mara Quill"], full_titles=["Harbour: The Glass Tide"])
    assert ss.same_title("Harbour: The Glass Tide", q)
    # T40 (item 1a): with a subtitle known, the bare short title is not this book's title
    assert not ss.same_title("Harbour", q)
    assert not ss.same_title("Harbour: The Salt Road", q)


def test_wikidata_parses_series_and_ordinal():
    result = run(ss.wikidata(fake(WIKIDATA), "Ember Road", ["Mara Quill"]))
    assert result["status"] == "found" and result["series"] == [["The Lantern Wardens", "2"]]


def test_order_stops_at_first_position_and_skips_missing_source():
    calls = []
    requests = {
        "hardcover:why": "no token",
        "audible": fake(AUDIBLE, calls=calls),
        "wikidata": fake(WIKIDATA, calls=calls),
    }
    record = run(ss.lookup("Ember Road", ["Mara Quill"], requests))
    assert [t["status"] for t in record["sources"]] == ["skipped", "found"]
    assert calls == ["1.0/catalog/products"]  # Wikidata not asked: Audible knew the position
    assert ss.position_source(record).startswith("audible")


def test_limit_or_failure_falls_through_and_never_raises():
    requests = {
        "hardcover": fake(error=AdapterError(FailureKind.RATE_LIMIT, "cooling down")),
        "audible": fake(error=RuntimeError("boom")),
        "wikidata": fake(WIKIDATA),
    }
    record = run(ss.lookup("Ember Road", ["Mara Quill"], requests))
    assert [t["status"] for t in record["sources"]] == ["limited", "failed", "found"]
    assert record["series"] == [["The Lantern Wardens", "2"]]


def test_every_source_failing_gives_no_facts():
    requests = {s: fake(error=RuntimeError("down")) for s in ss.SOURCES}
    record = run(ss.lookup("Ember Road", ["Mara Quill"], requests))
    assert record["series"] == [] and record["found_by"] is None
    assert ss.position_source(record).startswith("nothing found")


def test_title_fits_subtitles_but_not_other_books():
    assert ss.title_fits("Midkemia: The Chronicles of Pug", "Midkemia")
    assert ss.title_fits("The Ember Road", "Ember Road")
    assert not ss.title_fits("Ember Road Home", "Ember Road")


def _meta(xml):
    return ElementTree.fromstring(
        '<metadata xmlns="http://www.idpf.org/2007/opf" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">' + xml + "</metadata>"
    )


def test_epub_calibre_series_tags():
    meta = _meta(
        '<meta name="calibre:series" content="The Lantern Wardens"/>'
        '<meta name="calibre:series_index" content="2.0"/>'
    )
    assert epub_series(meta) == ["The Lantern Wardens", "2"]


def test_epub3_collection_tags():
    meta = _meta(
        '<meta property="belongs-to-collection" id="c1">The Lantern Wardens</meta>'
        '<meta refines="#c1" property="group-position">3</meta>'
    )
    assert epub_series(meta) == ["The Lantern Wardens", "3"]
    assert epub_series(_meta("")) is None


async def test_direct_requests_stop_asking_a_source_after_two_timeouts():
    """T40: Wikidata's query service under load times out; the replay
    stops asking it for the rest of the run instead of waiting on every book."""
    import httpx
    import pytest

    from app.adapters.contracts import AdapterError, FailureKind
    from app.domain.series_sources import DirectRequests

    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    direct = DirectRequests()
    direct.intervals["wikidata"] = 0
    await direct.client.aclose()
    direct.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ask = direct.requests()["wikidata"]
    for _ in range(2):
        with pytest.raises(AdapterError) as error:
            await ask("GET", "sparql", params={"q": str(len(calls))})
        assert error.value.kind == FailureKind.TIMEOUT
    with pytest.raises(AdapterError) as error:
        await ask("GET", "sparql", params={"q": "third"})
    assert error.value.kind == FailureKind.RATE_LIMIT and len(calls) == 2
    await direct.close()


def test_a_subtitle_that_only_labels_the_book_is_not_its_title():
    """T40 (live measure): "The Black Company: Chronicles of the Black Company, Book 1" is
    identified by its main title; "Harbour: The Salt Tide" keeps its subtitle."""
    from app.domain.series_sources import Query, same_title, without_label

    assert without_label("Ember Road: The Lantern Wardens, Book 2") == "Ember Road"
    assert without_label("Ember Road: A Lantern Wardens Novel") == "Ember Road"
    assert without_label("Harbour: The Salt Tide") == "Harbour: The Salt Tide"
    labelled = Query("Ember Road", ["Mara Quill"], ["Ember Road: The Lantern Wardens, Book 2"])
    assert not labelled.has_subtitle and same_title("Ember Road", labelled)
    real = Query("Harbour", ["Mara Quill"], ["Harbour: The Salt Tide"])
    assert real.has_subtitle and not same_title("Harbour", real)
