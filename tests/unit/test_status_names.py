"""One name per status: the server's half of the check. The web app's half
is apps/web/src/statusNames.test.ts; both read services/app/data/status_names.json."""

import ast
from pathlib import Path

from app.notifications.events import EVENTS, event_title
from app.status_names import every_name, former_names

APP = Path(__file__).parents[2] / "services/app"
# Not a status of a book, request or import.
OTHER = {
    "status_names.py",  # recognizes the message earlier builds stored
   
    "domain/curation_sources.py", "domain/discovery_catalog.py",
}  # fmt: skip


def _texts(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = {
        node.body[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    # Compared with a stored or received message, not shown by this line.
    compared = {
        part for node in ast.walk(tree) if isinstance(node, ast.Compare) for part in ast.walk(node)
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node not in docs
            and node not in compared
        ):
            yield node.lineno, node.value


def test_no_server_text_is_a_status_name_outside_the_list():
    listed = {name for name in every_name() if " " in name}
    former = {name.lower() for name in former_names()}
    wrong = []
    for path in sorted(APP.rglob("*.py")):
        name = str(path.relative_to(APP))
        if "migrations" in name or name in OTHER:
            continue
        for line, text in _texts(path):
            label = text.strip(" .:·")
            if label in listed or (label[:1].isupper() and label.lower() in former):
                wrong.append(f"{name}:{line} {text!r}")
    assert not wrong, "\n".join(wrong)


def test_a_held_step_is_notified_by_the_name_its_request_shows():
    assert event_title("operation.held", "/requests#downloads") == "Stuck"
    assert event_title("operation.held", "/organization/inspections?inspection=1") == (
        "Download review"
    )
    assert event_title("import.available", "/library") == "In library"
    assert event_title("unknown", "/library") is None
    assert "Stuck or Download review" in EVENTS.values()
