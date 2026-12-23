# Adds the read-only replay tools to an already built BiblioHound image, so the replay runs
# from the image alone. The context is fork/tools; see README.md there. "baseline_totals.json" is optional: an install's own earlier totals.
ARG BASE=dewarr:test-candidate
FROM ${BASE}
COPY decision_path.py replay_imports.py evaluate_bundle.py book_match_t35.py fix_cases.py README.md baseline_totals.json* /app/fork/tools/
