"""T37 (the plain-message rule as a named check): the waiting messages are one plain sentence."""

from types import SimpleNamespace

from app.domain import plain_messages, waiting_release


def op(decisions, message=""):
    return SimpleNamespace(
        payload={"decisions": decisions, "requirements": {"language": "en"}}, message=message
    )


def test_waiting_sentences_are_plain():
    lang = "The source does not confirm the required language"
    ident = "The source must corroborate the catalog title and author"
    cases = [
        op([]),
        op([{"reasons": [lang]}] * 8),
        op([{"reasons": [lang]}]),
        op([{"reasons": [ident]}] * 3),
        op([{"reasons": [ident]}]),
    ]
    for operation in cases:
        text = waiting_release.member_sentence(operation, "ebook")
        assert plain_messages.problem(text) is None, text
    eight = waiting_release.member_sentence(cases[1], "ebook")
    assert eight.startswith(
        "8 releases of this ebook were found but none could be confirmed as English"
    )


def test_the_check_names_what_is_wrong():
    assert plain_messages.problem(
        "Waiting for a source: No release qualified for automatic download: A (x), B (y) "
        "and 136 more. Automatic search will retry."
    )
    assert plain_messages.problem("Import failed (PublicationError)") == "names an error class"
    assert plain_messages.problem("Done. Next step.") == "2 sentences"
