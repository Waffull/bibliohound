"""Selection-side title/author identity, from release layouts of waiting requests.

T23-1 (2026-12-19): every release found for James, The Infinite Extent, Murder at
the Winter Fair, A Crown Imperilled and other waiting books was rejected as "not clearly
this book". Two classes are fixed here (the Soulseek folder forms are in test_slskd.py):
a source that credits the author separately and adds the series to the title. Public
book titles only; release names are written the way sources write them.
"""

from types import SimpleNamespace

import pytest

from app.domain.automatic_eligibility import collection_candidate
from app.domain.release_profiles import ReleasePreferences, assess_release

BOOKS = {
    "James": (["Percival Everett"], []),
    "The Infinite Extent": (["Dennis E. Taylor"], [{"name": "Bobiverse", "position": "6"}]),
    "Murder at the Winter Fair": (["Nicola Upson"], [{"name": "Josephine Tey", "position": "11"}]),
    "A Crown Imperilled": (["Raymond E. Feist"], [{"name": "The Chaoswar Saga", "position": "2"}]),
}


def release(title, authors, series=()):
    return SimpleNamespace(
        source="mam",
        source_id="x",
        indexer_id=None,
        title=title,
        raw_title=title,
        authors=authors,
        narrators=[],
        series=[SimpleNamespace(name=n, position=p) for n, p in series],
        isbn=None,
        details={},
        medium="ebook",
        formats=["epub"],
        language="en",
        seeders=5,
        size_bytes=1,
        protocol="torrent",
        tags=[],
        coverage=[],
        vip=False,
        freeleech=False,
        categories=[],
    )


def identity(book, title, authors):
    names, series = BOOKS[book]
    work = {"title": book, "authors": names, "identifiers": [], "series": series}
    return assess_release(release(title, authors), work, ReleasePreferences(), "ebook").identity


@pytest.mark.parametrize(
    "book,title,authors",
    [
        ("James", "James", ["Percival Everett"]),
        ("James", "James", ["Everett, Percival"]),
        ("James", "James: A Novel", ["Percival Everett"]),
        ("The Infinite Extent", "The Infinite Extent (Bobiverse, Book 6)", ["Dennis E. Taylor"]),
        ("The Infinite Extent", "The Infinite Extent", ["Dennis E Taylor"]),
        (
            "Murder at the Winter Fair",
            "Murder at the Winter Fair (Josephine Tey #11)",
            ["Nicola Upson"],
        ),
        (
            "A Crown Imperilled",
            "A Crown Imperilled: Book Two of the Chaoswar Saga",
            ["Raymond E. Feist"],
        ),
        (
            "A Crown Imperilled",
            "A Crown Imperilled (The Chaoswar Saga, Book 2)",
            ["Raymond E. Feist"],
        ),
        ("A Crown Imperilled", "The Chaoswar Saga 2 - A Crown Imperilled", ["Raymond E. Feist"]),
    ],
)
def test_this_book_is_confirmed(book, title, authors):
    assert identity(book, title, authors) == "corroborated"


@pytest.mark.parametrize(
    "book,title,authors",
    [
        # Another position, a range, another author, derivative works, another book.
        ("The Infinite Extent", "The Infinite Extent (Bobiverse, Book 5)", ["Dennis E. Taylor"]),
        ("The Infinite Extent", "The Infinite Extent (Bobiverse 4-6)", ["Dennis E. Taylor"]),
        ("The Infinite Extent", "The Infinite Extent (Bobiverse, Book 6)", ["Someone Else"]),
        ("The Infinite Extent", "The Infinite Extent: A Summary", ["Dennis E. Taylor"]),
        ("The Infinite Extent", "Heaven's River (Bobiverse, Book 4)", ["Dennis E. Taylor"]),
        ("James", "James and the Giant Peach", ["Roald Dahl"]),
        ("James", "Erasure", ["Percival Everett"]),
        ("James", "James (Part 1 of 3)", ["Percival Everett"]),
        ("A Crown Imperilled", "A Crown Imperilled (Chaoswar Saga 1-3)", ["Raymond E. Feist"]),
    ],
)
def test_wrong_books_are_not_confirmed(book, title, authors):
    assert identity(book, title, authors) != "corroborated"


def test_a_single_book_with_its_series_label_is_not_a_collection():
    names, series = BOOKS["The Infinite Extent"]
    work = {"title": "The Infinite Extent", "authors": names, "identifiers": [], "series": series}
    catalog = {"series": [{"name": "Bobiverse"}]}
    one = release("The Infinite Extent (Bobiverse, Book 6)", names, [("Bobiverse", "6")])
    pack = release("Bobiverse Books 4-6", names, [("Bobiverse", "4-6")])
    assert not collection_candidate(one, work, catalog)
    assert collection_candidate(pack, work, catalog)
