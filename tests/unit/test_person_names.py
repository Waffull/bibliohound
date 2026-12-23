"""Author spelling variants across many books (case D: requested downloads held for review).

Pairs come from public catalog, file-tag and indexer spellings of well-known authors.
"""

import pytest

from app.domain.person_names import authors_agree, same_person

SAME = [
    # Initials: spacing, periods, written together.
    ("H. G. Wells", "H.G. Wells"),
    ("H. G. Wells", "HG Wells"),
    ("J. R. R. Tolkien", "J.R.R. Tolkien"),
    ("J.R.R. Tolkien", "JRR Tolkien"),
    ("C. S. Lewis", "C.S. Lewis"),
    ("P. G. Wodehouse", "P.G. Wodehouse"),
    ("E. M. Forster", "E.M. Forster"),
    ("J. K. Rowling", "J.K. Rowling"),
    ("N. K. Jemisin", "N.K. Jemisin"),
    ("G. K. Chesterton", "G.K. Chesterton"),
    # Surname first.
    ("H. G. Wells", "Wells, H. G."),
    ("Jane Austen", "Austen, Jane"),
    ("Ursula K. Le Guin", "Le Guin, Ursula K."),
    ("Fyodor Dostoevsky", "Dostoevsky, Fyodor"),
    ("Kurt Vonnegut", "Vonnegut, Kurt"),
    # Initials against full given names, and missing middle names.
    ("H. G. Wells", "Herbert George Wells"),
    ("J. R. R. Tolkien", "John Ronald Reuel Tolkien"),
    ("Arthur Conan Doyle", "A. Conan Doyle"),
    ("Mary Shelley", "Mary Wollstonecraft Shelley"),
    ("Philip K. Dick", "Philip Kindred Dick"),
    ("George R. R. Martin", "George R.R. Martin"),
    ("Robert A. Heinlein", "Robert Heinlein"),
    ("Iain M. Banks", "Iain Banks"),
    # Accents and punctuation.
    ("Gabriel García Márquez", "Gabriel Garcia Marquez"),
    ("Émile Zola", "Emile Zola"),
    ("Stanisław Lem", "Stanislaw Lem"),
    ("Antoine de Saint-Exupéry", "Antoine de Saint Exupery"),
    ("Flannery O'Connor", "Flannery O’Connor"),
    ("Ursula K. Le Guin", "Ursula K. LeGuin"),
    # Honorifics and suffixes.
    ("Arthur Conan Doyle", "Sir Arthur Conan Doyle"),
    ("Kurt Vonnegut", "Kurt Vonnegut Jr."),
    ("Kurt Vonnegut Jr.", "Vonnegut, Kurt, Jr."),
    ("Terry Pratchett", "Sir Terry Pratchett"),
    # Given name / family name order.
    ("Liu Cixin", "Cixin Liu"),
    ("Murakami Haruki", "Haruki Murakami"),
    # Single names and case.
    ("Homer", "homer"),
    ("Voltaire", "VOLTAIRE"),
]

DIFFERENT = [
    ("H. G. Wells", "Orson Welles"),
    ("Stephen King", "Stephen Kingsley"),
    ("Stephen King", "Owen King"),
    ("Mary Shelley", "Percy Bysshe Shelley"),
    ("Alexandre Dumas", "Alexandre Dumas fils"),
    ("Martin Luther King Jr.", "Martin Luther King Sr."),
    ("Kingsley Amis", "Martin Amis"),
    ("Anne Brontë", "Emily Brontë"),
    ("Charlotte Brontë", "Emily Brontë"),
    ("J. R. R. Tolkien", "Christopher Tolkien"),
    ("Neil Gaiman", "Terry Pratchett"),
    ("Brandon Sanderson", "Brandon Mull"),
    ("Homer", "Homer Hickam"),
    ("C. S. Lewis", "Sinclair Lewis"),
    ("Margaret Atwood", "Margaret Weis"),
]


@pytest.mark.parametrize(("left", "right"), SAME)
def test_spelling_variants_name_the_same_person(left, right):
    assert same_person(left, right)
    assert same_person(right, left)


@pytest.mark.parametrize(("left", "right"), DIFFERENT)
def test_different_people_stay_different(left, right):
    assert not same_person(left, right)
    assert not same_person(right, left)


@pytest.mark.parametrize(
    ("catalog", "other"),
    [
        (["H. G. Wells"], ["Wells, H. G."]),
        (["Terry Pratchett", "Neil Gaiman"], ["Neil Gaiman & Terry Pratchett"]),
        (["Terry Pratchett", "Neil Gaiman"], ["Neil Gaiman, Terry Pratchett"]),
        (["Terry Pratchett", "Neil Gaiman"], ["Gaiman, Neil; Pratchett, Terry"]),
        (["Gabriel García Márquez"], ["Garcia Marquez, Gabriel"]),
        (["Ursula K. Le Guin"], ["Le Guin, Ursula K."]),
        (["J. R. R. Tolkien"], ["JRR Tolkien;"]),
    ],
)
def test_author_lists_agree(catalog, other):
    assert authors_agree(catalog, other)


@pytest.mark.parametrize(
    ("catalog", "other"),
    [
        (["Fyodor Dostoevsky"], ["Dostoevsky, Fyodor", "Constance Garnett"]),
        (["Leo Tolstoy"], ["Leo Tolstoy", "Louise Maude", "Aylmer Maude"]),
    ],
)
def test_extra_credits_only_where_the_caller_allows_them(catalog, other):
    assert authors_agree(catalog, other, allow_extra=True)
    assert not authors_agree(catalog, other)


@pytest.mark.parametrize(
    ("catalog", "other"),
    [
        (["H. G. Wells"], ["Jules Verne"]),
        (["Terry Pratchett", "Neil Gaiman"], ["Stephen Baxter"]),
        (["Stephen King"], ["Owen King"]),
        # An extra or missing co-author can mean another, co-written book.
        (["Alex Morgan"], ["Alex Morgan; Other Writer"]),
        (["Douglas Preston", "Lincoln Child"], ["Douglas Preston"]),
        (["Agatha Christie"], []),
        ([], ["Agatha Christie"]),
    ],
)
def test_author_lists_conflict(catalog, other):
    assert not authors_agree(catalog, other)
