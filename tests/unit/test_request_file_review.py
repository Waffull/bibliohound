"""T23 (C1): a held import's "In file review" fix, per viewer."""

from types import SimpleNamespace
from uuid import uuid4

from app.api.requests import HoldView, TargetView, file_review_for

FIX = "In file review, choose the right edition from the listed candidates"


def held(inspection_id=None, fix=FIX):
    hold = HoldView(
        stage="import",
        code="possible-matches",
        reason="Possible catalog matches need review",
        fix=fix,
    )
    return TargetView(
        slot="ebook", state="wanted", message="", hold=hold, inspection_id=inspection_id
    )


def test_an_administrator_gets_a_link_to_the_item_in_file_review():
    inspection = uuid4()
    target = held(inspection)
    file_review_for(target, SimpleNamespace(role="admin"))
    assert target.review_path == f"/organization/inspections?inspection={inspection}"
    assert target.hold.fix == FIX


def test_a_member_is_told_an_administrator_reviews_it():
    target = held()
    file_review_for(target, SimpleNamespace(role="member"))
    assert target.review_path is None
    assert "file review" not in target.hold.fix and "administrator" in target.hold.fix


def test_other_fixes_are_left_alone():
    target = held(fix="Check the download client folder mapping for this library, then use Recheck")
    file_review_for(target, SimpleNamespace(role="member"))
    assert target.hold.fix.startswith("Check the download client")
