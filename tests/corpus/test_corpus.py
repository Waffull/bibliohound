"""The import corpus through the full linked-download decision (see harness.py).

Run: uv run pytest tests/corpus -q
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from cases import CASES  # noqa: E402
from harness import decide  # noqa: E402
from known_failures import CEILING, KNOWN_FAILURES  # noqa: E402


def _agrees(expect, decision):
    if expect.startswith("import:"):  # "import:<basis>": also which edition it imports to
        return decision.outcome == "import" and decision.basis == expect.split(":", 1)[1]
    if ":" in expect:
        return decision.label == expect
    return decision.outcome == expect


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            case,
            id=case.id,
            marks=pytest.mark.xfail(reason=KNOWN_FAILURES[case.id], strict=True)
            if case.id in KNOWN_FAILURES
            else (),
        )
        for case in CASES
    ],
)
async def test_case(case, tmp_path):
    decision = await decide(case, tmp_path)
    assert _agrees(case.expect, decision), (
        f"{case.id}: expected {case.expect}, got {decision.label} at {decision.gate} "
        f"(gates passed: {', '.join(decision.trail) or 'none'}); {decision.reason}\n"
        + "\n".join(decision.details)
    )


def test_corpus_size():
    assert len(CASES) >= 150


def test_known_failures_only_go_down():
    ids = {case.id for case in CASES}
    assert set(KNOWN_FAILURES) <= ids, set(KNOWN_FAILURES) - ids
    assert len(KNOWN_FAILURES) <= CEILING, "known failures may only go down"
    for case_id, reason in KNOWN_FAILURES.items():
        assert re.match(r"Phase 1 item (\d+|\?): ", reason), case_id


async def test_hold_report_names_each_comparison(tmp_path):
    """2026-12-12: a hold shows what the file says and which check failed on which
    values (the replay prints the same report for every hold)."""
    case = next(case for case in CASES if case.id == "name-other-title")
    decision = await decide(case, tmp_path)
    assert decision.outcome == "hold"
    text = "\n".join(decision.details)
    assert 'requested: "The Quiet Harbor" by Alex Morgan' in text, text
    assert "file: The Silent Harbor - Alex Morgan.epub" in text, text
    tagged = next(case for case in CASES if case.id == "alt-catalog-other-subtitle")
    text = "\n".join((await decide(tagged, tmp_path / "tagged")).details)
    assert 'embedded: title "The Quiet Harbor: The Storm Returns"' in text, text
    assert 'authors "Alex Morgan"' in text, text
    assert (
        'title check: file "the quiet harbor: the storm returns" vs requested '
        '"The Quiet Harbor (Lights Over the Water)": DIFFERS' in text
    ), text
    assert "author check:" in text and "agrees" in text, text


def test_replay_reads_every_package_field(tmp_path):
    """The replay's raw package report: every title, creator, identifier and series."""
    import importlib.util

    from harness import build_epub

    tools = Path(__file__).resolve().parents[2] / "fork" / "tools" / "replay_imports.py"
    spec = importlib.util.spec_from_file_location("replay_imports_test", tools)
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    case = next(case for case in CASES if case.id == "live-we-are-legion-isbn")
    path = tmp_path / "book.epub"
    build_epub(path, case)
    text = "\n".join(replay.opf_facts(path))
    assert 'opf title: "We Are Legion (We Are Bob)"' in text, text
    assert 'opf creator: "Dennis E. Taylor"' in text, text
    assert '"9781' in text and "scheme=ISBN" in text, text
    assert "opf series: none" in text, text
    assert replay.opf_facts(tmp_path / "missing.epub")[0].startswith("opf: cannot read")
