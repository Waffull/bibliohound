"""Edition, publisher and format labels on file and release titles (#79, case D)."""

import pytest

from app.domain.title_matching import request_title_agrees, without_edition_qualifiers

AGREE = [
    ("The Invisible Man (AmazonClassics Edition)", "The Invisible Man"),
    ("Pride and Prejudice (Penguin Classics)", "Pride and Prejudice"),
    ("Frankenstein (Illustrated)", "Frankenstein"),
    ("Moby-Dick [Annotated]", "Moby-Dick"),
    ("Dracula (Dover Thrift Editions)", "Dracula"),
    ("Middlemarch (Oxford World's Classics)", "Middlemarch"),
    ("Jane Eyre (Wordsworth Classics)", "Jane Eyre"),
    ("War and Peace (Vintage Classics)", "War and Peace"),
    ("The Time Machine - Kindle Edition", "The Time Machine"),
    ("Great Expectations: Collector's Edition", "Great Expectations"),
    ("The Hobbit (75th Anniversary Edition)", "The Hobbit"),
    ("Ulysses (Annotated) [Illustrated]", "Ulysses"),
    ("Heart of Darkness [EPUB]", "Heart of Darkness"),
    ("The War of the Worlds", "The War of the Worlds (Penguin Classics)"),
]

DIFFERENT = [
    ("The Invisible Man (Summary)", "The Invisible Man"),
    ("Pride and Prejudice (Study Guide)", "Pride and Prejudice"),
    ("Dune (Graphic Novel Edition)", "Dune"),
    ("The Hobbit (Abridged Edition)", "The Hobbit"),
    ("Les Misérables (Volume 2 Edition)", "Les Misérables"),
    ("The Invisible Man (1933 Film)", "The Invisible Man"),
    ("The Time Machine (Young Readers Edition)", "The Time Machine"),
    ("The Time Ships", "The Time Machine"),
    # A translation changes the text (0.9.3 guard list): it holds for review.
    ("The Odyssey (Translated by Emily Wilson)", "The Odyssey"),
]


@pytest.mark.parametrize(("value", "work"), AGREE)
def test_edition_labels_do_not_change_the_book(value, work):
    assert request_title_agrees(value, work)


@pytest.mark.parametrize(("value", "work"), DIFFERENT)
def test_content_labels_and_other_titles_stay_different(value, work):
    assert not request_title_agrees(value, work)


def test_unrelated_brackets_are_kept():
    assert without_edition_qualifiers("The Expanse (Book 1)") == "The Expanse (Book 1)"
    assert without_edition_qualifiers("1984 (Nineteen Eighty-Four)") == (
        "1984 (Nineteen Eighty-Four)"
    )
