from datetime import date
from types import SimpleNamespace

from app.domain.waiting_release import found_nothing, outlook

TODAY = date(2026, 12, 11)


def editions(*items):
    return [{"editions": [{"medium": m, "release_date": d} for m, d in items]}]


def test_audible_original_without_ebook():
    facts = outlook(editions(("audio", "2026-09-10")), "ebook", TODAY)
    assert facts == {
        "known": True,
        "out": False,
        "expected": None,
        "available_as": ["audiobook"],
    }


def test_announced_ebook_date():
    facts = outlook(editions(("audio", "2026-09-10"), ("ebook", "2027-03-01")), "ebook", TODAY)
    assert not facts["out"] and facts["expected"] == "2027-03-01"


def test_released_ebook_or_unknown_editions_count_as_out():
    assert outlook(editions(("ebook", "2026-01-01")), "ebook", TODAY)["out"]
    assert outlook([{"editions": []}], "ebook", TODAY)["out"]  # no claim without data
    assert outlook([{"editions": [{"medium": "ebook"}]}], "ebook", TODAY)["out"]


def test_found_nothing_only_for_empty_unpinned_search():
    def op(**kw):
        base = {
            "status": "held",
            "message": "No releases were found on this search page. Try another search.",
            "payload": {"command": {}, "decisions": []},
        }
        return SimpleNamespace(**{**base, **kw})

    assert found_nothing(op())
    assert not found_nothing(op(payload={"command": {"result_id": "x"}, "decisions": []}))
    assert not found_nothing(op(payload={"command": {}, "decisions": [{"reasons": ["x"]}]}))
    assert not found_nothing(op(message="The download client for this release is not ready"))
    assert not found_nothing(op(status="completed"))
