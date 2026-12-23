"""T31: every hand-checked release name (test.28-test.31) keeps its verdict."""

import pytest

from app.domain.book_match import Candidate, match
from tests.unit.book_match_fixtures import CASES, CONTEXT_CASES, RULES, contradictions, rule_results


@pytest.mark.parametrize("book,cand,expected", CASES + CONTEXT_CASES)
def test_hand_checked_names(book, cand, expected):
    cand = cand if isinstance(cand, Candidate) else Candidate(cand)
    verdict = match(cand, book)
    assert verdict.accepted is expected, verdict.reason
    if cand.language is None:  # app mode: the structured language is the profile's
        assert match(cand, book, languages=False).accepted is expected


@pytest.mark.parametrize("rule", list(RULES))
def test_every_decided_rule_holds(rule):
    """T36: a decided rule that drops out fails by name."""
    ((name, ok, bad),) = [r for r in rule_results() if r[0] == rule]
    assert ok, bad


def test_fixtures_do_not_contradict_each_other():
    assert contradictions() == []


def test_placeholder_file_authors_are_missing_not_a_conflict():
    """T33 : calibre's "Unknown" creator is no author; the
    release's own title and author decide (And Then There Were None)."""
    from types import SimpleNamespace

    from app.domain.book_identity import (
        placeholder_author,
        release_names_book,
        without_placeholder_authors,
    )
    from app.importing.match_evidence import MatchEvidence

    assert placeholder_author("Unknown") and placeholder_author("Unknown Author")
    assert placeholder_author("") and placeholder_author("Anonymous", ["Agatha Christie"])
    assert not placeholder_author("Anonymous", ["Anonymous"])
    assert not placeholder_author("Agatha Christie")
    facts = MatchEvidence(titles=["and then there were none"], authors=[["Unknown"]])
    facts = without_placeholder_authors(facts, ["Agatha Christie"])
    assert facts.authors == []
    work = SimpleNamespace(
        title="And Then There Were None", authors=["Agatha Christie"], language="en"
    )
    release = {"title": "Agatha Christie - And Then There Were None (epub)", "authors": []}
    assert release_names_book(work, release, facts)
    other = {"title": "Ten Little Soldiers - Someone Else (epub)", "authors": []}
    assert not release_names_book(work, other, facts)


def test_unknown_creator_file_imports_on_the_release_evidence():
    from types import SimpleNamespace

    from app.importing.linked_download import agrees_with_request
    from app.importing.match_evidence import MatchEvidence

    work = SimpleNamespace(
        title="And Then There Were None",
        authors=["Agatha Christie"],
        language="en",
        metadata_fields={},
    )
    facts = MatchEvidence(titles=["and then there were none"], authors=[["Unknown"]])
    release = {"source": "prowlarr", "title": "Agatha Christie - And Then There Were None (epub)"}
    assert agrees_with_request(work, release, facts)
    assert not agrees_with_request(work, {"source": "prowlarr", "title": "Other - Book"}, facts)
