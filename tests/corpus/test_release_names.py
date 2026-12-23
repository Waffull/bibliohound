"""Release-name corpus (T24, 2026-12-19): exact names from the test.24 replay.

Every case is one indexer release name and the catalog book it was found for, and whether
the name confirms that book (title and author) for automatic download. The positive
cases were rejected by test.24; the negative ones must stay rejected. Public book titles.
"""

# ruff: noqa: E501
# Exact release names from the replay are kept whole.
from types import SimpleNamespace

import pytest

from app.domain.automatic_eligibility import collection_candidate
from app.domain.release_names import read_name
from app.domain.release_profiles import indexer_title_authors

MIDKEMIA = {"title": "Midkemia", "authors": ["Raymond E. Feist", "Stephen Abrams"], "series": []}
EXTENT = {
    "title": "The Infinite Extent",
    "authors": ["Dennis E. Taylor"],
    "series": [{"name": "Bobiverse", "position": "6"}],
}
RIVER = {
    "title": "Heaven's River",
    "authors": ["Dennis E. Taylor"],
    "series": [{"name": "Bobiverse", "position": "4"}],
}
CROWN = {"title": "A Crown Imperilled", "authors": ["Raymond E. Feist"], "series": []}
SERPENTWAR = {"title": "The Serpentwar Saga", "authors": ["Raymond E. Feist"], "series": []}
JAMES = {"title": "James", "authors": ["Percival Everett"], "series": []}

CASES = [
    # (book, release name, confirms the book)
    (
        MIDKEMIA,
        "Raymond E Feist - [Riftwar] - Midkemia- The Chronicles of Pug - Stephen Abrams (v5.0) (epub)",
        True,
    ),
    (
        MIDKEMIA,
        "Midkemia: The Cronicles of Pug (Riftwar) by Raymond E. Feist 2013 [EPUB] [Retail]",
        True,
    ),
    (MIDKEMIA, "Raymond E Feist - Die Erben von Midkemia 1 - Silberdorn (epub)", False),
    (MIDKEMIA, "Die Legenden von Midkemia 3 - Raymond E. Feist", False),
    (EXTENT, "Dennis E Taylor - [Bobiverse 06] - The Infinite Extent (epub)", True),
    (EXTENT, "The Infinite Extent (Bobiverse, Book 6) by Dennis E. Taylor 2024 [EPUB]", True),
    (EXTENT, "Dennis E Taylor - [Bobiverse 04] - Heaven's River (epub)", False),
    (EXTENT, "The Infinite Extent (Bobiverse, Book 5) by Dennis E. Taylor 2024 [EPUB]", False),
    (EXTENT, "Dennis E Taylor - [Bobiverse 01-06] - The Infinite Extent (epub)", False),
    (EXTENT, "The Infinite Extent: A Summary by Dennis E. Taylor", False),
    (RIVER, "Dennis E Taylor - [Bobiverse 04] - Heaven's River (epub)", True),
    (CROWN, "Raymond E Feist - [Chaoswar Saga 02] - A Crown Imperilled (epub)", True),
    (CROWN, "Feist, Raymond E. - Chaoswar 02 A Crown Imperilled", True),
    (CROWN, "Raymond E Feist - [Chaoswar Saga 01] - A Kingdom Besieged (epub)", False),
    (CROWN, "Feist - A Crown Imperilled", False),
    (CROWN, "A Crown Imperilled (Part 1 of 3) - Raymond E Feist", False),
    (SERPENTWAR, "The Serpentwar Saga (The Serpentwar Saga, Books 1-4) by Raymond E. Feist", True),
    (SERPENTWAR, "Raymond E Feist - [Serpentwar Saga 01] - Shadow of a Dark Queen (epub)", False),
    (JAMES, "Percival Everett - James (2024) [EPUB]", True),
    (JAMES, "James by Percival Everett", True),
    (JAMES, "Roald Dahl - James and the Giant Peach (epub)", False),
    (JAMES, "Henry James - The Turn of the Screw", False),
    # T25-3: a cycle number before the series tag, no saved series.
    (CROWN, "Raymond E Feist - [10 Chaoswar Saga 02] - A Crown Imperilled (epub)", True),
    (CROWN, "Raymond.E.Feist-A.Crown.Imperilled.2012.RETAIL.EPUB-LiBRiCiDE", True),
    (CROWN, "Raymond E. Feist - A Crown Imperilled (retail) (epub)-LiBRiCiDE", True),
    (CROWN, "Raymond Feist - A Crown Imperilled v5.0 (epub)", True),
    (CROWN, "A Crown Imperilled - Stephen King", False),
    (SERPENTWAR, "The Serpentwar Saga 4-book Bundle by Raymond E. Feist [EPUB]", True),
    (SERPENTWAR, "The Serpentwar Saga Books 2-3 by Raymond E. Feist [EPUB]", False),
]


@pytest.mark.parametrize("book,name,confirms", CASES, ids=[c[1][:60] for c in CASES])
def test_release_name_confirms_only_the_requested_book(book, name, confirms):
    reading = read_name(name, book)
    assert reading.confirmed is confirms, (reading.author_text, reading.title_text, reading.why)
    release = SimpleNamespace(source="prowlarr", title=name, raw_title=name, authors=[])
    assert bool(indexer_title_authors(release, book)) is confirms


def test_the_requested_omnibus_is_not_a_pack_but_its_books_see_one():
    name = "The Serpentwar Saga (The Serpentwar Saga, Books 1-4) by Raymond E. Feist"
    release = SimpleNamespace(
        source="prowlarr",
        title=name,
        raw_title=name,
        authors=[],
        tags=[],
        details={},
        coverage=[],
        series=[],
    )
    assert not collection_candidate(release, SERPENTWAR, None)
    book_one = {"title": "Shadow of a Dark Queen", "authors": ["Raymond E. Feist"], "series": []}
    assert collection_candidate(release, book_one, None)


@pytest.mark.parametrize(
    ("book", "name", "outcome", "why", "years"),
    [
        # T25-3: the year is a token of its own, never part of the author.
        (
            MIDKEMIA,
            "Midkemia: The Cronicles of Pug (Riftwar) by Raymond E. Feist 2013 [EPUB] [Retail]",
            "clean",
            "",
            [2013],
        ),
        # Rejected for the right reason: the title, not the author.
        (
            EXTENT,
            "Dennis E Taylor - [Bobiverse 04] - Heaven's River (epub)",
            "title not found",
            "title not found: the name's title reads \"Heaven's River\"",
            [],
        ),
        (
            CROWN,
            "A Crown Imperilled - Stephen King",
            "author not found",
            "author not found: the name credits 'Stephen King'",
            [],
        ),
        (
            CROWN,
            "Raymond E Feist - [Chaoswar Saga 01] - A Kingdom Besieged (epub)",
            "title not found",
            "title not found: the name's title reads 'A Kingdom Besieged'",
            [],
        ),
    ],
)
def test_the_reason_names_what_is_missing(book, name, outcome, why, years):
    reading = read_name(name, book)
    assert reading.outcome == outcome, reading.summary()
    assert reading.why.startswith(why), reading.why
    assert reading.years == years
