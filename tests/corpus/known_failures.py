"""Corpus cases the current build gets wrong, each with the Phase 1 item that fixes it.

Rules (2026-12-11): the count goes down (CEILING is lowered with each fix) and
rises only when a newly found live failure is added as a case with its item number;
every fix report gives the count before and after. A case that
starts passing must be removed here: its strict xfail then fails the corpus run.
"Phase 1 item ?" marks a new finding that is not yet assigned to an item.
"""

KNOWN_FAILURES: dict[str, str] = {}

# Only goes down (lowered with each fix). It may rise only when a newly found live failure
# is added as a corpus case with its item number (2026-12-11; the testing
# rule A). 20 -> 24 on 2026-12-11: four live Zombie Rules holds, item 6.
CEILING = 0  # 24 -> 2 (branch 2: items 11 and 6, 22 cases); 2 -> 1 (item 5); 1 -> 0 (item 12)
