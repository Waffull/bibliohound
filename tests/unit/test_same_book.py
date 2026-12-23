from app.domain.same_book import same_book
from app.importing import hold_reasons


def test_same_book_uses_variant_rules():
    assert same_book(
        "Not Till We Are Lost", ["Dennis E. Taylor"], "Not Till We Are Lost", ["Dennis E Taylor"]
    )
    assert same_book("First Harbor", ["Alex Morgan"], "First Harbor", ["Morgan, Alex"])
    assert not same_book("First Harbor", ["Alex Morgan"], "Another Shore", ["Alex Morgan"])
    assert not same_book("First Harbor", ["Alex Morgan"], "First Harbor", ["Sam Lee"])
    assert not same_book("First Harbor", [], "First Harbor", ["Alex Morgan"])


def test_destination_holds_have_specific_fixes():
    for reason, code in [
        ('The library folder holds a different book ("X" by Y)', "library-folder-other-book"),
        (
            'The library folder already holds this book ("X" by Y), but the library '
            "inventory has no item linked to it",
            "library-copy-not-linked",
        ),
    ]:
        record = hold_reasons.explain(reason)
        assert record["code"] == code, record
        assert "check the library destination settings" not in record["fix"].lower()


def test_different_books_by_same_author_do_not_match():
    author = ["Frank Herbert"]
    assert not same_book("Dune Messiah", author, "Dune", author)
    assert not same_book("Dune", author, "Dune Messiah", author)
    assert not same_book(
        "Heaven's River", ["Dennis E. Taylor"], "Not Till We Are Lost", ["Dennis E. Taylor"]
    )
    assert not same_book("Bobiverse 2", ["Dennis E. Taylor"], "Bobiverse 3", ["Dennis E. Taylor"])
    assert not same_book("Volume 1", author, "Volume 2", author)
