"""The application is BiblioHound wherever a person reads its name.

"Dewarr" stays only where a person does not read it as this application's name: the credit
to the project this is a fork of, links to it, and the internal names that existing installs
depend on. Anything else fails here.
"""

import ast
import json
import re
from pathlib import Path

import pytest

from app.brand import AppResponse, current_name

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "apps/web"
OLD = re.compile(r"dewarr", re.I)

# Server strings a person never reads as the name: (file, text the string contains).
INTERNAL = {
    ("brand.py", "Dewarr"),  # what is replaced
    ("importing/publication.py", "Dewarr folder access check"),  # content of a probe file
}
# README sections that credit and explain the fork.
CREDIT_SECTIONS = {"", "Why a fork?", "For Dewarr", "Contributors"}
CREDIT_DOCS = {"docs/TESTING-METHODOLOGY.md", "docs/releases/v1.0.0.md"}
# What someone who already runs Dewarr has to know, with the image to go back to.
COMING = "Coming from Dewarr"
OLD_IMAGE = "ghcr.io/logabell/dewarr:v0.3.9"


def shown_strings(path: Path):
    """The strings of a Python file, without docstrings."""
    tree = ast.parse(path.read_text())
    docs = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in docs:
            value = node.value.decode(errors="ignore") if type(node.value) is bytes else node.value
            if isinstance(value, str):
                yield node.lineno, value


def test_server_text_uses_the_current_name():
    found = []
    base = ROOT / "services/app"
    for path in base.rglob("*.py"):
        name = path.relative_to(base).as_posix()
        if name.startswith("db/migrations/"):
            continue  # frozen; the trigger's text is renamed when it is sent
        for line, value in shown_strings(path):
            if "Dewarr" in value and not any(
                name == file and text in value for file, text in INTERNAL
            ):
                found.append(f"{name}:{line}: {value[:80]}")
    assert found == []


def test_web_text_uses_the_current_name():
    found = []
    files = [WEB / "index.html", *(WEB / "public/assets").glob("*")]
    files += [p for p in (WEB / "src").rglob("*") if p.suffix in {".ts", ".tsx", ".css"}]
    for path in files:
        if path.suffix in {".png", ".ico"}:
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            # "dewarr" is the internal id of a Library review tab.
            if OLD.search(line.replace('"dewarr"', "")):
                found.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()[:80]}")
    assert found == []


def test_documentation_uses_the_current_name():
    found = []
    files = [ROOT / "README.md", ROOT / "compose.yaml", *(ROOT / "deploy").glob("*.yaml")]
    files += [
        path
        for path in (ROOT / "docs").rglob("*.md")
        # Old release notes and upstream's issue write-ups stay as written.
        if not path.relative_to(ROOT).as_posix().startswith(("docs/issues/", "docs/releases/v0."))
    ]
    for path in files:
        name, section = path.relative_to(ROOT).as_posix(), ""
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if line.startswith("#"):
                section = line.lstrip("# ")
            coming = COMING in line or "came from Dewarr" in line or section == COMING
            if coming or name in CREDIT_DOCS:
                line = line.replace(OLD_IMAGE, "")
            credit = name in CREDIT_DOCS or (name == "README.md" and section in CREDIT_SECTIONS)
            if (
                "Dewarr" in line.replace("X-Dewarr-Proxy-Token", "") and not (credit or coming)
            ) or re.search(
                r"ghcr\.io/logabell|raw\.githubusercontent\.com/logabell|Waffull/dewarr", line, re.I
            ):
                found.append(f"{name}:{number}: {line.strip()[:80]}")
    assert found == []


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("Dewarr cannot write to /books.", "BiblioHound cannot write to /books."),
        ("Refresh it in Dewarr, then retry; Dewarr's worker", None),
        ("Dewarr: 3 updates", "BiblioHound: 3 updates"),
        # Paths, addresses, file names and headers are values, not the name.
        ("/mnt/Dewarr/books", "/mnt/Dewarr/books"),
        ("Dewarr.epub", "Dewarr.epub"),
        ("X-Dewarr-Proxy-Token", "X-Dewarr-Proxy-Token"),
        (None, None),
    ],
)
def test_stored_text_is_shown_with_the_current_name(stored, shown):
    result = current_name(stored)
    if shown is None and stored is not None:
        assert "Dewarr" not in result and result.count("BiblioHound") == 2
    else:
        assert result == shown


def test_responses_rename_stored_messages_only():
    body = {
        "title": "Dewarr",  # a book, list or connection someone named
        "message": "Dewarr imported this copy",
        "evidence": {"hold": {"reason": "Dewarr stopped", "fix": "Open Dewarr"}},
        "reasons": ["Dewarr could not read it"],
        "path": "/mnt/Dewarr",
        "notes": "A fork of [Dewarr](https://github.com/logabell/dewarr)",
    }
    shown = json.loads(AppResponse(body).body)
    assert shown == {
        **body,
        "message": "BiblioHound imported this copy",
        "evidence": {"hold": {"reason": "BiblioHound stopped", "fix": "Open BiblioHound"}},
        "reasons": ["BiblioHound could not read it"],
    }
