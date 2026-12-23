import pytest

from app.adapters.contracts import AdapterError
from app.adapters.hardcover_identifiers import HC_IDENTIFIERS, search, title_prefix_page


async def test_identifier_lookup_expands_isbn_forms_and_keeps_edition_evidence():
    async def query(document, variables):
        assert document == HC_IDENTIFIERS
        assert variables == {"isbns": ["0306406152", "9780306406157"], "asins": ["B000000001"]}
        return {
            "editions": [
                {
                    "id": 7,
                    "book_id": 42,
                    "isbn_10": "0306406152",
                    "language": {"code2": "en"},
                    "book": {
                        "id": 42,
                        "title": "A book",
                        "cached_contributors": [{"author": {"name": "Writer"}}],
                    },
                }
            ]
        }

    value = await search(query, [("isbn", "9780306406157"), ("asin", "B000000001")])
    assert value.items[0].external_id == "42"
    assert value.items[0].editions[0].identifiers == {"isbn_10": "0306406152"}
    assert not value.has_more


async def test_identifier_book_mismatch_rejected():
    async def query(*args):
        return {"editions": [{"id": 7, "book_id": 42, "book": {"id": 43, "title": "Wrong book"}}]}

    with pytest.raises(AdapterError):
        await search(query, [("isbn", "9780306406157")])


def test_title_lookup_filters_search_results_by_title_prefix():
    """T37: no ``_ilike`` (Hardcover answers it with 403); the search page is filtered."""
    from types import SimpleNamespace

    from app.adapters.hardcover_identifiers import HC_IDENTIFIERS as identifiers_query

    assert "_ilike" not in identifiers_query and "_like" not in identifiers_query
    from app.adapters.catalog_types import BookData

    page = SimpleNamespace(
        items=[
            BookData(provider="hardcover", external_id=f"hardcover:{i}", title=title)
            for i, title in enumerate(["Magician: Apprentice", "The Last Magician", "magician"])
        ]
    )
    titles = [item.title for item in title_prefix_page(page, "Magician").items]
    assert titles == ["Magician: Apprentice", "magician"]
