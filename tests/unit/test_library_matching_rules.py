"""T43: library matching uses the release-matching rules."""

from types import SimpleNamespace as N

import pytest

from app.domain.book_identity import library_choice


def book(title, authors):
    return N(title=title, authors=authors, language="en", provisional=False, catalog_public=True)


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
def test_named_library_items_match(title, authors, catalog_title, catalog_authors):
    work = book(catalog_title, catalog_authors)
    assert library_choice(N(title=title, authors=authors), [work]) is work


def test_another_author_does_not_match():
    work = book("Dungeon Crawler Carl", ["Matt Dinniman"])
    item = N(title="Dungeon Crawler Carl: A LitRPG/Gamelit Adventure", authors=["Someone Else"])
    assert library_choice(item, [work]) is None


def test_whole_title_wins_over_the_main_title():
    short, whole = book("Dune", ["Frank Herbert"]), book("Dune: Messiah", ["Frank Herbert"])
    item = N(title="Dune: Messiah", authors=["Frank Herbert"])
    assert library_choice(item, [short, whole]) is whole


def test_a_distinct_work_subtitle_is_not_optional():
    work = book("The Expanse", ["James S. A. Corey"])
    item = N(title="The Expanse: Book Two", authors=["James S. A. Corey"])
    assert library_choice(item, [work]) is None
