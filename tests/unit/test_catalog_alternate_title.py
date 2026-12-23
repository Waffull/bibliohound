"""Item 5 (#79): a catalog title's bracketed alternate title or series label is optional.

Live case: "We Are Legion (We Are Bob)" by Dennis E. Taylor; releases and files name only
"We Are Legion", so the right release was rejected and the file held as another book.
"""

from types import SimpleNamespace

import pytest

from app.domain.release_profiles import indexer_title_authors
from app.domain.series_identity import title_outside_series_note, title_with_extra_part
from app.domain.title_matching import catalog_title_base, compatible_title

LEGION = "We Are Legion (We Are Bob)"


@pytest.mark.parametrize(
    "title,base",
    [
        (LEGION, "We Are Legion"),
        ("Leviathan Wakes (The Expanse, #1)", "Leviathan Wakes"),
        ("Red Rising (Red Rising Saga #1)", "Red Rising"),
        ("The Quiet Harbor (Harbor Lights, Book 2)", "The Quiet Harbor"),
        ("The Quiet Harbor", None),
        ("The Quiet Harbor: We Are Bob", None),  # a colon subtitle has its own rules
        ("The Quiet Harbor (Book 2)", None),  # a bare volume label names no series
        ("The Quiet Harbor (Part One)", None),
        ("The Quiet Harbor (Abridged)", None),
        ("The Quiet Harbor (Study Guide)", None),
        ("The Quiet Harbor (Movie Tie-In Edition)", None),
        ("The Quiet Harbor (Collected Stories)", None),
        ("The Quiet Harbor (1984)", None),
        ("The Quiet Harbor (Harbor Lights 2)", None),  # position without a series marker
        ("(We Are Bob)", None),
        ("1984 (2)", None),
    ],
)
def test_catalog_title_base(title, base):
    assert catalog_title_base(title) == base


@pytest.mark.parametrize(
    "file_title,agrees",
    [
        ("We Are Legion", True),
        ("We Are Legion (We Are Bob)", True),
        ("We Are Legion: We Are Bob", True),
        ("we are legion", True),
        ("We Are Bob", False),  # the alternate alone is not the title
        ("We Are Legion: Book 2", False),
        ("We Are Legion: The Storm Returns", False),  # a different subtitle
        ("We Are Legion (Bobiverse #2)", False),
        ("We Are", False),
    ],
)
def test_file_or_release_title_against_alternate_catalog_title(file_title, agrees):
    assert compatible_title(file_title, LEGION) is agrees


def test_identified_or_extra_subtitle_options_do_not_widen_the_base():
    # The note already is the catalog's subtitle: no other subtitle is extra.
    assert not compatible_title("We Are Legion: The Storm Returns", LEGION, identified=True)
    assert not compatible_title(
        "We Are Legion: The Storm Returns", LEGION, allow_extra_subtitle=True
    )


def test_only_the_catalog_side_is_optional():
    # A file that adds a bracket is judged by the file rules (item 11), not this one.
    assert not compatible_title("We Are Legion", "We Are Legion (Book 2)")
    assert compatible_title("We Are Legion (We Are Bob)", "We Are Legion") is False


def test_series_helpers_try_the_catalog_base():
    work = {"title": LEGION, "series": [{"name": "Bobiverse", "position": "1"}]}
    assert title_outside_series_note("We Are Legion (Bobiverse #1)", work) == "we are legion"
    assert title_outside_series_note("We Are Legion (Bobiverse #2)", work) is None
    assert title_with_extra_part("We Are Legion: Bobiverse, Book 1", work) == "we are legion"
    # A different descriptive subtitle is not extra when the catalog names its own.
    assert title_with_extra_part("We Are Legion: The Storm Returns", work) is None


def _release(title):
    return SimpleNamespace(source="prowlarr", title=title, raw_title=title, authors=[])


@pytest.mark.parametrize(
    "release_title,matched",
    [
        ("Dennis E. Taylor - We Are Legion", True),
        ("We Are Legion - Dennis E. Taylor", True),
        ("We Are Legion by Dennis E. Taylor", True),
        ("Dennis E. Taylor - We Are Legion (We Are Bob)", True),
        ("We Are Legion (Bobiverse #1) - Dennis E. Taylor", True),
        ("We Are Legion (Bobiverse #2) - Dennis E. Taylor", False),
        ("Dennis E. Taylor - We Are Bob", False),
        ("Jonah Reyes - We Are Legion", False),
    ],
)
def test_release_names_select_the_alternate_title_book(release_title, matched):
    work = {
        "title": LEGION,
        "authors": ["Dennis E. Taylor"],
        "series": [{"name": "Bobiverse", "position": "1"}],
    }
    found = indexer_title_authors(_release(release_title), work)
    assert (found == ["Dennis E. Taylor"]) is matched, found


SAVED = {"title": "We Are Legion", "series": [{"name": "Bobiverse", "position": "1"}]}
PLAIN = {"title": "We Are Legion", "series": []}


@pytest.mark.parametrize(
    "file_title,work,identified,agrees",
    [
        # The live direction: plain catalog title, longer file title.
        ("We Are Legion (We Are Bob)", PLAIN, False, True),
        ("We Are Legion (We Are Bob) (Bobiverse Book 1)", PLAIN, False, True),
        ("We Are Legion (We Are Bob) (Bobiverse Book 1)", SAVED, False, True),
        ("We Are Legion (We Are Bob): Bobiverse, Book 1", SAVED, False, True),
        ("We Are Legion (We Are Bob) - Bobiverse 1", SAVED, False, True),
        ("We Are Legion (We Are Bob) (Bobiverse 1)", SAVED, False, True),
        ("We Are Legion (We Are Bob) (Bobiverse Book 1) (English Edition)", SAVED, False, True),
        ("We Are Legion (We Are Bob) (Bobiverse 1)", PLAIN, True, True),  # ISBN proves it
        ("We Are Legion (We Are Bob) (Bobiverse 1)", PLAIN, False, False),  # nothing proves it
        ("We Are Legion (We Are Bob) (Bobiverse Book 2)", SAVED, False, False),
        ("We Are Legion (We Are Bob): The Storm Returns", PLAIN, False, False),  # two subtitles
        ("We Are Legion (Study Guide)", PLAIN, True, False),
        ("We Are Legion (Part 1 of 3)", PLAIN, True, False),
        ("We Are Legion (We Are Bob) (Bobiverse 1-3)", PLAIN, True, False),
    ],
)
def test_file_title_with_several_extra_parts(file_title, work, identified, agrees):
    found = title_with_extra_part(file_title, work, identified=identified)
    assert (found is not None) is agrees, found


def test_series_prefix_then_alternate_title():
    from app.domain.series_identity import title_outside_series_prefix

    assert title_outside_series_prefix("Bobiverse 01 - We Are Legion (We Are Bob)", SAVED)
    assert not title_outside_series_prefix("Bobiverse 02 - We Are Legion (We Are Bob)", SAVED)
