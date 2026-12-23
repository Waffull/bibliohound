"""Series-note formats across many series (#116): brackets, parentheses, Book/#/Vol./No."""

from types import SimpleNamespace

import pytest

from app.domain.catalog_titles import display_title
from app.domain.release_profiles import indexer_title_authors
from app.domain.series_identity import (
    series_note_agrees,
    title_outside_series_note,
    title_outside_series_prefix,
)

BOOKS = {
    "fifteens": ("The Fifteens", "David Achord", "Zombie Rules", "7"),
    "dune": ("Children of Dune", "Frank Herbert", "Dune", "3"),
    "expanse": ("Caliban's War", "James S. A. Corey", "The Expanse", "2"),
    "mistborn": ("The Well of Ascension", "Brandon Sanderson", "Mistborn", "2"),
    "discworld": ("Guards! Guards!", "Terry Pratchett", "Discworld", "8"),
    "witcher": ("The Tower of Swallows", "Andrzej Sapkowski", "The Witcher", "6"),
    "murderbot": ("Artificial Condition", "Martha Wells", "The Murderbot Diaries", "2"),
    "poirot": ("Murder on the Orient Express", "Agatha Christie", "Hercule Poirot", "10"),
    "wheel": ("The Fires of Heaven", "Robert Jordan", "The Wheel of Time", "5"),
    "novella": ("Edgedancer", "Brandon Sanderson", "The Stormlight Archive", "2.5"),
}


def work(key):
    title, author, series, position = BOOKS[key]
    return {
        "title": title,
        "authors": [author],
        "series": [{"name": series, "position": position}],
    }


# (book, note, expected) for a prefix/suffix note that must name the exact position.
NOTES = [
    ("fifteens", "[Zombie Rules 07]", True),
    ("fifteens", "(Zombie Rules 7)", True),
    ("fifteens", "Zombie Rules [07]", True),
    ("fifteens", "[Zombie Rules, Book 7]", True),
    ("fifteens", "{Zombie Rules #7}", True),
    ("dune", "[Dune 03]", True),
    ("dune", "(Dune, Book Three)", True),
    ("dune", "Dune Book 3", True),
    ("dune", "Dune #3", True),
    ("dune", "[Dune III]", True),
    ("expanse", "(The Expanse, #2)", True),
    ("expanse", "[Expanse 02]", True),
    ("expanse", "Expanse Vol. 2", True),
    ("mistborn", "Mistborn No. 2", True),
    ("mistborn", "[Mistborn Book 2]", True),
    ("discworld", "[Discworld 08]", True),
    ("discworld", "(Discworld Novel 8)", False),  # "Novel" is not a position word.
    ("witcher", "[The Witcher 06]", True),
    ("witcher", "(Witcher, Volume 6)", True),
    ("murderbot", "[The Murderbot Diaries 02]", True),
    ("poirot", "(Hercule Poirot #10)", True),
    ("poirot", "[Hercule Poirot 10]", True),
    ("wheel", "[Wheel of Time 05]", True),
    ("wheel", "(The Wheel of Time, Book Five)", True),
    ("novella", "[Stormlight Archive 2.5]", True),
    # Wrong positions, ranges, extra labels and other series stay unproven.
    ("fifteens", "[Zombie Rules 06]", False),
    ("fifteens", "[Zombie Rules 01-03]", False),
    ("fifteens", "[Zombie Rules 07] [Retail]", False),
    ("dune", "[Dune 3.5]", False),
    ("dune", "[Dune Messiah 2]", False),
    ("expanse", "[Expanse 02-03]", False),
    ("mistborn", "[Mistborn Book 2 & 3]", False),
    ("novella", "[Stormlight Archive 2]", False),
    ("wheel", "[Wheel of Time]", False),
]


@pytest.mark.parametrize(("book", "note", "expected"), NOTES)
def test_series_notes_need_the_exact_position(book, note, expected):
    assert series_note_agrees(note, work(book)["series"], require_position=True) is expected


@pytest.mark.parametrize(
    ("book", "value"),
    [
        ("fifteens", "[Zombie Rules 07] - The Fifteens"),
        ("fifteens", "[Zombie Rules 07] The Fifteens"),
        ("dune", "(Dune 3) Children of Dune"),
        ("expanse", "[The Expanse 02]: Caliban's War"),
        ("discworld", "Discworld #8 - Guards! Guards!"),
        ("wheel", "[Wheel of Time 05] The Fires of Heaven"),
    ],
)
def test_series_prefix_keeps_the_complete_title(book, value):
    assert title_outside_series_prefix(value, work(book)) == display_title(work(book)["title"])


@pytest.mark.parametrize(
    ("book", "value", "expected"),
    [
        ("fifteens", "The Fifteens (Zombie Rules, #7)", True),
        ("fifteens", "The Fifteens [Zombie Rules 07]", True),
        ("dune", "Children of Dune: Dune Book 3", True),
        ("mistborn", "The Well of Ascension - Mistborn Book 2", True),
        ("witcher", "The Tower of Swallows [The Witcher]", True),
        ("poirot", "Murder on the Orient Express (Hercule Poirot, Book 10)", True),
        ("poirot", "Murder on the Orient Express (Miss Marple 10)", False),
        ("dune", "Children of Dune [Dune Messiah]", False),
    ],
)
def test_series_suffix_notes_after_the_complete_title(book, value, expected):
    assert (title_outside_series_note(value, work(book)) is not None) is expected


@pytest.mark.parametrize(
    ("book", "release"),
    [
        ("fifteens", "David Achord - [Zombie Rules 07] - The Fifteens (epub)"),
        ("fifteens", "David Achord - (Zombie Rules 7) - The Fifteens"),
        ("fifteens", "David Achord - Zombie Rules [07] - The Fifteens"),
        ("dune", "Frank Herbert - [Dune 03] - Children of Dune (epub)"),
        ("expanse", "James S. A. Corey - [The Expanse 02] - Caliban's War (epub)"),
        ("mistborn", "Brandon Sanderson - [Mistborn 02] - The Well of Ascension"),
        ("wheel", "Robert Jordan - [Wheel of Time 05] - The Fires of Heaven (epub)"),
    ],
)
def test_bracketed_series_releases_corroborate_the_book(book, release):
    item = SimpleNamespace(source="prowlarr", title=release, raw_title=release, authors=[])
    assert indexer_title_authors(item, work(book)) == work(book)["authors"]


@pytest.mark.parametrize(
    ("book", "release"),
    [
        ("fifteens", "David Achord - [Zombie Rules 06] - The Fifteens (epub)"),
        ("fifteens", "David Achord - [Zombie Rules 01-03] - The Fifteens (epub)"),
        ("dune", "Frank Herbert - [Dune 02] - Children of Dune (epub)"),
    ],
)
def test_wrong_or_ranged_series_releases_stay_unproven(book, release):
    item = SimpleNamespace(source="prowlarr", title=release, raw_title=release, authors=[])
    assert indexer_title_authors(item, work(book)) == []
