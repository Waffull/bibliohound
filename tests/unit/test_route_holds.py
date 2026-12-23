"""T41: imports held for the library route."""

from types import SimpleNamespace as NS
from uuid import uuid4

from app.importing.route_holds import SCHEDULED, decide, route_hold

POLICY = NS(id=uuid4(), generation=5)


def test_route_holds_are_recognised_and_taken_folders_are_not():
    held = ("Checking import configuration: Automatic import route needs verification and "
            "renewed approval (PublicationError)")  # fmt: skip
    assert route_hold(held) and route_hold(held, SCHEDULED)
    assert route_hold("BiblioHound's staging folder is inside this Grimmory library", SCHEDULED)
    assert not route_hold("Destination exists and belongs to another item")
    assert not route_hold("Title and author do not match the file")


def test_ready_route_retries_and_follows_a_verified_folder_approval():
    row = NS(policy_id=POLICY.id, policy_generation=4)
    assert decide(True, "ok", POLICY, row, followed=True) == (True, True, "ok")
    retry, carry, why = decide(True, "ok", POLICY, row, followed=False)
    assert (retry, carry) == (False, False) and "by hand" in why


def test_same_generation_retries_without_carrying_and_not_ready_waits():
    row = NS(policy_id=POLICY.id, policy_generation=5)
    assert decide(True, "ok", POLICY, row, followed=False) == (True, False, "ok")
    assert decide(False, "not verified", POLICY, row, followed=True) == (
        False, False, "not verified")  # fmt: skip
    other = NS(policy_id=uuid4(), policy_generation=5)
    assert decide(True, "ok", POLICY, other, followed=True)[0] is False
    assert decide(True, "ok", POLICY, None, followed=False) == (True, False, "ok")  # manual
