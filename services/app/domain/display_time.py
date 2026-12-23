"""Times shown to people in request text (T22, 2026-12-18).

A date alone ("Next automatic search: 2026-12-18") cannot say how long until the next
search, so request text gives the time too, in the installation's display time zone
(``BOOK_DISPLAY_TIMEZONE``, default America/New_York): "2026-12-18 9:23 AM EST", with
EST or EDT as daylight saving applies on that date.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import get_settings


def zone():
    try:
        return ZoneInfo(get_settings().display_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def shown(value: datetime) -> str:
    """'2026-12-18 9:23 AM EST' for an aware datetime (naive values are taken as UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    local = value.astimezone(zone())
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%Y-%m-%d} {hour}:{local:%M %p} {local.tzname()}"
