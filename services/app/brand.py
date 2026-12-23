"""The application's name, and how text stored under its earlier name is shown.

BiblioHound is a fork of Dewarr. Databases, environment variables, folder prefixes and
headers keep the earlier name, so an existing install keeps working. Messages that an
earlier version stored are shown with the current name; nothing in the schema changes.
"""

import re

from fastapi.responses import JSONResponse

NAME = "BiblioHound"
EARLIER_NAME = "Dewarr"
REPOSITORY = "Waffull/bibliohound"
PROJECT_URL = f"https://github.com/{REPOSITORY}"

# The name as a word in a sentence; never inside a path, address or file name.
_EARLIER = re.compile(rf"(?<![\w/\\.@-]){EARLIER_NAME}(?![\w/\\@-]|\.\w)")
# Fields that hold text the application wrote. Titles, names, paths, release notes and
# everything else a person or another service wrote is never touched.
TEXT_FIELDS = frozenset(
    "acquisition_message action attempt_message combine_reason conflicts decision_note detail "
    "details download_message error explanation file_conflicts filter_reason fix issue issues "
    "last_error last_message limitation limitations message message_details msg next_action "
    "outcome pending_checks problem read_issues reason reasons repair_message review_message "
    "reviews_warning summary transfer_notes warning warnings why".split()
)


def current_name(text):
    """``text`` with the application's current name; anything but a string is returned as is."""
    return _EARLIER.sub(NAME, text) if isinstance(text, str) else text


def current_names(value, field: str | None = None):
    """A JSON value with the current name in every field that holds the application's text."""
    if isinstance(value, dict):
        return {key: current_names(item, key) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [current_names(item, field) for item in value]
    return current_name(value) if field in TEXT_FIELDS else value


class AppResponse(JSONResponse):
    """JSON whose stored messages carry the current name."""

    def render(self, content) -> bytes:
        body = super().render(content)
        if EARLIER_NAME.encode() not in body:
            return body
        return super().render(current_names(content))
