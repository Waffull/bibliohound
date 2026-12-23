import json
from pathlib import Path

import pytest

from app.domain.catalog_titles import (
    identity_authors,
    names_one_part,
    parse_title_labels,
    recording_kind,
)

CASES = json.loads((Path(__file__).parents[1] / "fixtures" / "library-titles.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[case["title"] for case in CASES])
def test_library_titles_split_into_book_and_recording(case):
    labels = parse_title_labels(case["title"])
    assert labels.title == case["base"]
    assert labels.part == case.get("part")
    assert labels.part_total == case.get("part_total")
    assert labels.abridged == case.get("abridged")
    assert labels.series == case.get("series")
    assert labels.sequence == case.get("sequence")
    assert labels.series_title == case.get("series_title")
    assert recording_kind(case["title"], case["authors"]) == case.get("kind")
    kept, credits = identity_authors(case["authors"])
    assert kept == case.get("identity_authors", case["authors"])
    assert credits == case.get("credits", [])


@pytest.mark.parametrize(
    "title",
    [
        "The Giver of Stars: A Study Guide",
        "Red Rising: The Graphic Novel",
        "The Silo Saga Omnibus",
        "Harry Potter Box Set",
        "Dark Age: Summary",
    ],
)
def test_different_content_is_never_stripped(title):
    assert parse_title_labels(title).title == title


@pytest.mark.parametrize("title", ["Book 3 of 2", "Part 0 of 3", "(1 of 3)"])
def test_impossible_or_bare_part_numbers_are_kept(title):
    labels = parse_title_labels(title)
    assert labels.part is None
    assert labels.title == title


def test_labels_in_either_order_are_removed_once():
    labels = parse_title_labels("Dark Age [Dramatized Adaptation] (2 of 3) (Unabridged)")
    assert (labels.title, labels.part, labels.part_total) == ("Dark Age", 2, 3)
    assert labels.dramatized and labels.abridged is False
    assert parse_title_labels("Dark Age (1 of 3) (2 of 3)").title == "Dark Age (1 of 3)"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("The Quiet Harbor Part 1 of 3 - Alex Morgan", True),
        ("The Quiet Harbor (Part 2 of 2) [epub]", True),
        ("The Quiet Harbor part 3 of 3", True),
        ("The Quiet Harbor - Alex Morgan", False),
        ("The Quiet Harbor Part 4 of 3", False),
        ("The Quiet Harbor Part 1 of 1", False),
        ("Counterpart 1 of 3", False),
        ("The Quiet Harbor Parts 1-3 of 3", False),
    ],
)
def test_a_release_name_says_it_is_one_part_anywhere_in_it(name, expected):
    """Item 12: the part label is often followed by an author or tag."""
    assert names_one_part(name) is expected
