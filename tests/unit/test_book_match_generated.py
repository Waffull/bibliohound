"""T35 (redesign): generated layouts and counter-cases over public books."""

import pytest

from app.domain.book_match import Candidate, match
from tests.unit.book_match_generated import cases

CASES = cases()


@pytest.mark.parametrize("book,name,expected", CASES, ids=[c[1][:60] for c in CASES])
def test_generated_layouts(book, name, expected):
    verdict = match(Candidate(name), book)
    assert verdict.accepted is expected, verdict.reason


def test_corpus_is_wide():
    assert len(CASES) >= 850
