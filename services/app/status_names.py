"""The one list of status names, shared with the web app.

``data/status_names.json`` is the list. The web build imports the same file, so the left
menu, tabs, chips, messages, notifications and the replay cannot name one status twice.
"""

import json
from functools import cache
from pathlib import Path

GROUPS = (
    "requests", "steps", "review", "books", "copies", "downloads", "imports", "problems",
)  # fmt: skip


@cache
def _data() -> dict:
    return json.loads(
        (Path(__file__).parent / "data" / "status_names.json").read_text(encoding="utf-8")
    )


def group(name: str) -> dict[str, str]:
    return _data()[name]


def status_name(key: str, *, within: tuple[str, ...] = ("requests", "steps")) -> str:
    """The name of a status key; an unknown key is an error, never a new name."""
    for name in within:
        if key in _data()[name]:
            return _data()[name][key]
    raise KeyError(key)


def every_name() -> list[str]:
    return [name for group_name in GROUPS for name in _data()[group_name].values()]


def former_names() -> dict[str, str]:
    """Earlier names of a status -> the name it has now."""
    return _data()["former"]


# The message of a target that waits for approval. The long form is what builds before
# test.44.1 stored on the target; it is still recognized, never shown.
PENDING_MESSAGE = status_name("pending")
PENDING_MESSAGES = {PENDING_MESSAGE, "Waiting for approval"}
