"""T22 (2026-12-18): request text gives times in Eastern time, EST or EDT."""

from datetime import UTC, datetime, timedelta

from app.config import get_settings
from app.domain.display_time import shown
from app.domain.waiting_release import timing


def test_times_follow_daylight_saving_on_that_date():
    assert shown(datetime(2026, 12, 18, 14, 23, tzinfo=UTC)) == "2026-12-18 9:23 AM EST"
    assert shown(datetime(2026, 7, 4, 4, 5, tzinfo=UTC)) == "2026-07-04 12:05 AM EDT"
    assert shown(datetime(2026, 3, 8, 6, 59, tzinfo=UTC)) == "2026-03-08 1:59 AM EST"
    assert shown(datetime(2026, 3, 8, 7, 0, tzinfo=UTC)) == "2026-03-08 3:00 AM EDT"


def test_another_zone_and_a_bad_zone(monkeypatch):
    monkeypatch.setattr(get_settings(), "display_timezone", "Europe/London")
    assert shown(datetime(2026, 12, 18, 14, 23, tzinfo=UTC)) == "2026-12-18 2:23 PM GMT"
    monkeypatch.setattr(get_settings(), "display_timezone", "Not/AZone")
    assert shown(datetime(2026, 12, 18, 14, 23, tzinfo=UTC)) == "2026-12-18 2:23 PM UTC"


def test_timing_says_when_the_next_automatic_search_is(monkeypatch):
    monkeypatch.setattr(get_settings(), "wanted_research_hours", 20)
    now = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    last = now - timedelta(hours=2)
    assert timing(last, now) == (
        "Last searched 2026-12-18 1:00 PM EST. "
        "Next automatic search: within an hour after 2026-12-19 9:00 AM EST."
    )
    assert timing(now - timedelta(hours=21), now).endswith(
        "Next automatic search: at the next hourly run."
    )
    assert timing(None, now) == "Not searched yet. It is searched at the next hourly run."
    monkeypatch.setattr(get_settings(), "wanted_research_hours", 0)
    assert timing(last, now).endswith("Automatic searching is turned off.")
