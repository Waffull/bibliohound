"""T25-1 author rule and T25-2 collection titles (2026-12-19)."""

import pytest

from app.domain.person_names import credits_request
from app.domain.title_matching import collection_title_agrees, request_title_agrees

FEIST_ABRAMS = ["Raymond E. Feist", "Stephen Abrams"]


@pytest.mark.parametrize(
    ("catalog", "file", "identified", "expected"),
    [
        (FEIST_ABRAMS, ["Raymond E Feist"], False, True),  # first-listed author
        (FEIST_ABRAMS, ["Feist, Raymond E."], False, True),
        (FEIST_ABRAMS, ["Stephen Abrams"], False, False),  # co-author alone
        (FEIST_ABRAMS, ["Stephen Abrams"], True, True),  # co-author plus edition ISBN
        (FEIST_ABRAMS, ["Raymond E. Feist", "Someone Else"], False, True),  # extras fine
        (FEIST_ABRAMS, ["Feist"], False, False),  # surname only is not the author in full
        (FEIST_ABRAMS, ["Someone Else"], True, False),
        (["Raymond E. Feist"], ["Someone Else"], True, False),
        (FEIST_ABRAMS, ["Raymond E. Feist, Stephen Abrams"], False, True),
    ],
)
def test_credits_request(catalog, file, identified, expected):
    assert credits_request(catalog, file, identified=identified) is expected


SW = "The Serpentwar Saga"


@pytest.mark.parametrize(
    ("value", "work", "expected"),
    [
        ("The Serpentwar Saga 4-book Bundle", SW, True),
        ("The Serpentwar Saga: Books 1-4", SW, True),
        ("Serpentwar Saga (Books 1-4)", SW, True),
        ("The Serpentwar Saga Box Set", SW, True),
        ("The Complete Serpentwar Saga", SW, True),
        ("The Serpentwar Saga Omnibus", SW, True),
        ("The Serpentwar Saga Books 2-3", SW, False),  # part of the collection
        ("The Riftwar Saga 3-book Bundle", SW, False),
        ("The Serpentwar Saga Companion", SW, False),
        ("Serpentwar", SW, False),  # names no collection itself
        ("The Dark Tower", "The Dark Tower Series", False),  # book 7, not the series
        ("The Dark Tower Box Set", "The Dark Tower Series", True),
        ("Magician 3-book Bundle", "Magician", False),  # the request is not a collection
    ],
)
def test_collection_title(value, work, expected):
    assert collection_title_agrees(value, work) is expected
    assert request_title_agrees(value, work) is expected
