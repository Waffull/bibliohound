from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.importing.grouping import ReviewedFile, ReviewedGroup, regroup
from app.importing.inspection import InspectedGroup, inspect_download
from app.importing.match_evidence import (
    MatchEvidence,
    catalog_identifiers,
    group_evidence,
    identifier,
    isbn_forms,
    isbn_key,
    language_key,
)
from app.importing.matching import candidate_evidence
from tests.media_fixtures import audio, epub, pdf


@pytest.mark.parametrize(
    "value",
    [
        "123456789X",
        "1-234-56789-X",
        "9781234567897",
        "urn:isbn:123456789X",
        "ISBN-13: 978-1-234-56789-7",
    ],
)
def test_equivalent_isbns_are_validated_and_normalized(value):
    assert isbn_key(value) == "9781234567897"
    assert isbn_forms(isbn_key(value)) == {"9781234567897", "123456789X"}


def test_identifiers_are_namespaced_and_invalid_values_do_not_gain_identity():
    assert identifier(None, "B012345678") is None
    assert identifier("ASIN", "b012345678") == ("asin", "B012345678")
    assert identifier(None, "urn:asin:B012345678") == ("asin", "B012345678")
    assert isbn_key("9781234567890") is None
    assert isbn_key("an ISBN mentioned in text 9781234567897") is None
    assert identifier("uuid", "123456789X") is None
    # #78: Calibre's Kindle ASIN schemes, as attribute or "scheme:value" prefix.
    for scheme, value in [
        ("MOBI-ASIN", "B00ABCDEFG"),
        ("AMAZON", "b00abcdefg"),
        ("amazon_uk", "B00ABCDEFG"),
        ("AMAZON_CO_JP", "B00ABCDEFG"),
        (None, "amazon:B00ABCDEFG"),
        (None, "amazon_de:B00ABCDEFG"),
        (None, "mobi-asin:B00ABCDEFG"),
    ]:
        assert identifier(scheme, value) == ("asin", "B00ABCDEFG"), (scheme, value)
    assert identifier("MOBI-ASIN", "7b3c1d2e-aaaa-bbbb-cccc-1234567890ab") is None
    assert identifier("amazonian", "B00ABCDEFG") is None
    assert identifier("calibre", "B00ABCDEFG") is None
    assert catalog_identifiers({"isbn_10": "123456789X", "isbn13": "9781234567897"}) == {
        ("isbn", "9781234567897")
    }
    assert language_key("eng") == language_key("EN")
    assert language_key("en-US") == language_key("en-GB") == "en"
    assert language_key("en-US") != language_key("de-DE")


def test_epub_identifier_assertions_are_preserved_and_never_read_from_filenames(tmp_path):
    root = tmp_path.resolve()
    epub(root / "pack/9780306406157.epub", isbn="urn:isbn:123456789X")
    snapshot = inspect_download(root, "pack")
    group = InspectedGroup(**snapshot["groups"][0])
    facts = group_evidence(snapshot, group)
    assert facts.model_dump()["identifiers"] == [{"namespace": "isbn", "value": "9781234567897"}]
    assert facts.titles == ["first harbor"] and not facts.issues
    assert snapshot["files"][0]["metadata"]["identifier_assertions"] == [
        {"scheme": None, "value": "urn:isbn:123456789X"}
    ]


def test_group_conflicts_and_companion_identifiers_are_distinct(tmp_path):
    root = tmp_path.resolve()
    audio(
        root / "pack/book.mp3",
        tags={"asin": "B012345678", "language": "eng", "date": "2024", "abridged": "false"},
    )
    pdf(root / "pack/notes.pdf", title="Other book", author="Other author")
    snapshot = inspect_download(root, "pack")
    group = regroup(
        snapshot,
        [
            ReviewedGroup(
                files=[
                    ReviewedFile(path="book.mp3"),
                    ReviewedFile(path="notes.pdf", role="supplement"),
                ]
            )
        ],
        [],
    ).groups[0]
    facts = group_evidence(snapshot, group)
    assert facts.model_dump()["identifiers"] == [{"namespace": "asin", "value": "B012345678"}]
    assert facts.titles == ["first harbor"]
    assert facts.narrators == [["jordan lee"]] and facts.languages == ["en"]
    assert facts.years == [2024] and facts.abridged == [False]
    assert not facts.issues


def test_multiple_narrator_credits_use_explicit_separator_not_person_name_commas(tmp_path):
    root = tmp_path.resolve()
    audio(root / "pack/book.mp3", narrator="Smith, Jane; Jordan Lee; JORDAN LEE")
    snapshot = inspect_download(root, "pack")
    facts = group_evidence(snapshot, InspectedGroup.model_validate(snapshot["groups"][0]))
    assert facts.narrators == [["jordan lee", "smith, jane"]]
    assert facts.authors == [["alex morgan"]]
    assert not facts.issues


def test_contradictory_ebook_formats_cannot_be_silently_matched(tmp_path):
    root = tmp_path.resolve()
    epub(root / "pack/book.epub", isbn="urn:isbn:123456789X")
    pdf(root / "pack/book.pdf", title="Other book")
    snapshot = inspect_download(root, "pack")
    group = regroup(
        snapshot,
        [
            ReviewedGroup(
                files=[ReviewedFile(path="book.epub"), ReviewedFile(path="book.pdf")],
                same_edition=True,
            )
        ],
        [],
    ).groups[0]
    facts = group_evidence(snapshot, group)
    assert "Files disagree about title" in facts.issues
    snapshot["files"][0]["metadata"]["identifier_assertions"].append(
        {"scheme": None, "value": "urn:isbn:invalid"}
    )
    assert "An embedded edition identifier is invalid" in group_evidence(snapshot, group).issues


@pytest.mark.parametrize(
    "other,conflict",
    [
        ("Angels and Demons", False),
        ("Angels ＆ Demons", False),
        ("Angels Demons", True),
        ("Angels or Demons", True),
        ("Angels & Demons: Study Guide", True),
        ("Angels & Demons (Abridged)", True),
        ("Angels & Demons 2", True),
    ],
)
def test_embedded_title_spelling_variants_preserve_distinct_content(other, conflict):
    snapshot = {
        "files": [
            {
                "path": f"{index}.mp3",
                "state": "inspected",
                "technical": {"tags": {"album": title, "artist": "Dan Brown"}},
            }
            for index, title in enumerate(["Angels & Demons", other])
        ]
    }
    group = SimpleNamespace(
        medium="audio",
        files=[SimpleNamespace(path=file["path"], role="media") for file in snapshot["files"]],
    )
    facts = group_evidence(snapshot, group)
    assert ("Files disagree about title" in facts.issues) is conflict
    # Keep source spellings as evidence; equivalence never supplies an identifier.
    assert not facts.identifiers
    assert facts.authors == [["dan brown"]]


def facts_and_version():
    work = SimpleNamespace(
        id=uuid4(), title="First Harbor", authors=["Alex Morgan"], language="en", metadata_fields={}
    )
    version = SimpleNamespace(
        id=uuid4(),
        work_id=work.id,
        title="First Harbor",
        medium="audio",
        language="eng",
        publication_year=2024,
        narrators=["Jordan Lee"],
        abridged=False,
        identifiers={"asin": "B012345678"},
    )
    facts = MatchEvidence(
        titles=["first harbor"],
        authors=[["alex morgan"]],
        narrators=[["jordan lee"]],
        languages=["en"],
        years=[2024],
        abridged=[False],
        identifiers=[{"namespace": "asin", "value": "B012345678"}],
    )
    return facts, version, work


@pytest.mark.parametrize(
    "changed",
    ["narrator", "language", "year", "abridged", "title", "author", "identifier"],
)
@pytest.mark.parametrize("pending", [False, True])
def test_identifier_does_not_override_contradictory_recording_evidence(changed, pending):
    facts, version, work = facts_and_version()
    assert not candidate_evidence(facts, version, work, work, False).conflicts
    if changed == "narrator":
        version.narrators = ["Casey Reed"]
    elif changed == "language":
        version.language = "fr"
    elif changed == "year":
        version.publication_year = 2025
    elif changed == "abridged":
        version.abridged = True
    elif changed == "title":
        work.title = version.title = "Second Harbor"
    elif changed == "author":
        work.authors = ["Different Writer"]
    elif changed == "identifier":
        version.identifiers = {"asin": "B098765432"}
    candidate = candidate_evidence(facts, version, work, work, pending)
    assert candidate.conflicts
    if pending and changed in {"title", "author", "identifier"}:
        # A pending catalog review is waived only by identifier, title and authors.
        assert "Resolve this catalog version's pending metadata conflict" in candidate.conflicts


def test_pending_review_is_waived_only_by_identifier_title_and_authors():
    """Item 3 (2026-12-14): a pending catalog refresh does not hold a file that names
    this edition by identifier with agreeing title and authors."""
    from app.importing.matching import PENDING_REVIEW_WAIVED, pending_review_waived

    facts, version, work = facts_and_version()
    candidate = candidate_evidence(facts, version, work, work, True)
    assert not candidate.conflicts and PENDING_REVIEW_WAIVED in candidate.reasons
    evidence = {"group": {"candidates": [candidate.model_dump(mode="json")]}}
    assert pending_review_waived(evidence, "group", version.id)
    assert not pending_review_waived(evidence, "other-group", version.id)
    assert not pending_review_waived(evidence, "group", uuid4())
    assert not pending_review_waived(None, "group", version.id)
    # The proof is the frozen evidence: a stored candidate with any conflict is not waived.
    tampered = candidate.model_dump(mode="json")
    tampered["conflicts"] = ["Language differs"]
    assert not pending_review_waived({"group": {"candidates": [tampered]}}, "group", version.id)
    tampered = candidate.model_dump(mode="json")
    tampered["identifier_match"] = False
    assert not pending_review_waived({"group": {"candidates": [tampered]}}, "group", version.id)
    facts.identifiers = []
    candidate = candidate_evidence(facts, version, work, work, True)
    assert "Resolve this catalog version's pending metadata conflict" in candidate.conflicts
    assert PENDING_REVIEW_WAIVED not in candidate.reasons


@pytest.mark.parametrize(
    ("catalog", "embedded", "conflicts"),
    [
        # The ISBN names the edition: an ASIN the catalog does not list is not a conflict.
        ({"isbn_13": "9781000000016"}, [("isbn", "9781000000016"), ("asin", "B0CORPUS01")], False),
        # The catalog lists a different ASIN for this edition: still a conflict.
        (
            {"isbn_13": "9781000000016", "asin": "B0CORPUS02"},
            [("isbn", "9781000000016"), ("asin", "B0CORPUS01")],
            True,
        ),
        # An ISBN the catalog lacks is never waived, even next to a matching one.
        (
            {"isbn_13": "9781000000016"},
            [("isbn", "9781000000016"), ("isbn", "9781000000023")],
            True,
        ),
        # Only the ASIN matches: an ISBN the catalog lacks still conflicts.
        ({"asin": "B0CORPUS01"}, [("isbn", "9781000000016"), ("asin", "B0CORPUS01")], True),
        # No identifier matches: nothing is waived.
        ({"isbn_13": "9781000000023"}, [("isbn", "9781000000016"), ("asin", "B0CORPUS01")], True),
    ],
)
def test_an_isbn_match_is_not_blocked_by_an_asin_the_catalog_lacks(catalog, embedded, conflicts):
    """T15-3 (2026-12-16): extra non-edition identifiers never block a matching ISBN."""
    facts, version, work = facts_and_version()
    version.medium, version.narrators = "ebook", []
    facts.narrators = []
    version.identifiers = catalog
    facts = MatchEvidence(
        **{
            **facts.model_dump(),
            "identifiers": [{"namespace": key, "value": value} for key, value in embedded],
        }
    )
    candidate = candidate_evidence(facts, version, work, work, False)
    unsupported = "Catalog identifiers do not support all embedded assertions"
    assert (unsupported in candidate.conflicts) is conflicts


@pytest.mark.parametrize(
    ("file_authors", "identified", "agrees"),
    [
        # T25-1 (2026-12-19) replaces the every-requested-author rule.
        ([["alex morgan"]], True, True),  # first-listed author, edition identified
        ([["alex morgan"]], False, True),  # first-listed author alone is enough
        ([["mira vale"]], True, True),  # another catalog author, with the identifier
        ([["mira vale"]], False, False),  # another catalog author, no identifier
        ([["alex morgan", "jonah reyes"]], False, True),  # extra people are fine
        ([["jonah reyes"]], True, False),  # nobody the catalog lists
        ([], True, False),  # no authors at all are never "some of them"
    ],
)
def test_some_requested_authors_with_an_edition_identifier(file_authors, identified, agrees):
    """T15-4/T25-1: Honoured Enemy credits Feist only (catalog Feist + Forstchen)."""
    from app.importing.matching import AUTHORS_SUBSET_IDENTIFIED

    facts, version, work = facts_and_version()
    work.authors = ["Alex Morgan", "Mira Vale"]
    facts = MatchEvidence(
        **{
            **facts.model_dump(),
            "authors": file_authors,
            "identifiers": facts.model_dump()["identifiers"] if identified else [],
        }
    )
    candidate = candidate_evidence(facts, version, work, work, False)
    assert (AUTHORS_SUBSET_IDENTIFIED in candidate.reasons) is agrees
    assert ("Embedded authors are missing or differ" in candidate.conflicts) is not agrees


def test_edition_labels_are_not_a_different_title():
    from app.domain.catalog_titles import stripped_title, titles_agree

    facts, version, work = facts_and_version()
    facts.titles = ["first harbor (unabridged)"]
    assert stripped_title("First Harbor (Unabridged)") == "First Harbor"
    assert titles_agree(facts.titles, [work.title, version.title])
    candidate = candidate_evidence(facts, version, work, work, False)
    assert "Embedded title agrees" in candidate.reasons
    facts.titles = ["first harbor: the graphic novel"]
    assert (
        "Embedded title is missing or differs"
        in candidate_evidence(facts, version, work, work, False).conflicts
    )


def test_file_edition_survives_identifier_noise_and_a_language_name():
    from app.importing.file_editions import edition_blocker, edition_fields

    work = SimpleNamespace(title="Cloud Atlas", language="en")
    group = SimpleNamespace(
        title="Cloud Atlas (Unabridged)", medium="audio", narrators=["Scott Brick"]
    )
    facts = MatchEvidence(
        languages=["english"],
        identifiers=[
            {"namespace": "isbn", "value": "9780812994735"},
            {"namespace": "isbn", "value": "9780340822780"},
        ],
        issues=[
            "An embedded edition identifier is invalid",
            "Multiple edition identifiers require review",
        ],
    )
    assert edition_blocker(facts) is None
    fields = edition_fields(work, group, facts)
    assert fields["title"] == "Cloud Atlas"
    assert fields["language"] == "en"
    assert fields["abridged"] is False
    assert fields["identifiers"] == {}
    assert fields["narrators"] == ["Scott Brick"]
    facts.issues = ["Some files have not passed content inspection"]
    assert edition_blocker(facts) == "Some files have not passed content inspection"
    facts.issues = ["Files disagree about title"]
    assert edition_blocker(facts) == "Files disagree about title"


def test_unknown_narrator_and_missing_title_are_not_automatic_evidence():
    facts, version, work = facts_and_version()
    facts.narrators = []
    assert (
        "Narrator evidence is missing or differs"
        in candidate_evidence(facts, version, work, work, False).conflicts
    )
    facts.titles = []
    assert (
        "Embedded title is missing or differs"
        in candidate_evidence(facts, version, work, work, False).conflicts
    )


def test_identified_ebook_accepts_short_title_and_keeps_meaningful_subtitles():
    facts, version, work = facts_and_version()
    version.medium = "ebook"
    work.title = version.title = "First Harbor: A Journey Through the History of Coastal Life"
    assert not candidate_evidence(facts, version, work, work, False).conflicts
    for title in ("First Harbor: Volume 2", "First Harbor: A Study Guide", "Second Harbor"):
        facts.titles = [title]
        assert (
            "Embedded title is missing or differs"
            in candidate_evidence(facts, version, work, work, False).conflicts
        )


def test_calibre_asin_schemes_are_read_and_uuids_are_not_invalid(tmp_path):
    root = tmp_path.resolve()
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'xmlns:opf="http://www.idpf.org/2007/opf"><metadata '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>First Harbor</dc:title><dc:creator>Alex Morgan</dc:creator>"
        "<dc:language>en</dc:language>"
        '<dc:identifier opf:scheme="MOBI-ASIN">B00ABCDEFG</dc:identifier>'
        '<dc:identifier opf:scheme="calibre">7b3c1d2e-aaaa-bbbb-cccc-1234567890ab</dc:identifier>'
        '</metadata><manifest><item id="chapter" href="chapter.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="chapter"/></spine></package>'
    )
    epub(root / "pack/book.epub", metadata=opf)
    snapshot = inspect_download(root, "pack")
    facts = group_evidence(snapshot, InspectedGroup(**snapshot["groups"][0]))
    assert facts.model_dump()["identifiers"] == [{"namespace": "asin", "value": "B00ABCDEFG"}]
    assert not facts.issues
    uuid_only = opf.replace("B00ABCDEFG", "7b3c1d2e-aaaa-bbbb-cccc-1234567890ab")
    epub(root / "other/book.epub", metadata=uuid_only)
    snapshot = inspect_download(root, "other")
    facts = group_evidence(snapshot, InspectedGroup(**snapshot["groups"][0]))
    assert facts.identifiers == [] and not facts.issues
