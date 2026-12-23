"""T41: a member sees one plain sentence that says what
happens next; the technical stage, reason and fix move to Details."""

from types import SimpleNamespace as NS

from app.api.requests import HoldView, member_view
from app.domain.plain_messages import _MEMBER_NEXT, member_next, problem


def test_every_member_sentence_is_one_plain_sentence():
    for sentence in [*_MEMBER_NEXT.values(), member_next(None, None)]:
        assert problem(sentence) is None, sentence


def test_member_sees_what_happens_next_and_admin_keeps_the_hold():
    hold = HoldView(stage="library", code="approval-changed",
                    reason="Automatic import route needs verification and renewed approval",
                    fix="Open the library's automatic import settings")  # fmt: skip
    target = NS(hold=hold, state="wanted", details=None, message="x", review_message="x")
    member_view(target, NS(role="member"))
    assert target.hold is None
    assert target.message == member_next("library", "approval-changed")
    assert "renewed approval" in target.details and "PublicationError" not in target.message
    admin_target = NS(hold=hold, state="wanted", details=None, message="x", review_message="x")
    member_view(admin_target, NS(role="admin"))
    assert admin_target.hold is hold
