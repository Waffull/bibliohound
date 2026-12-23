"""T40: the staging prediction judges the live mount, not the
replay's read-only view; what it cannot know is "UNKNOWN" with the reason."""

import json
import os
from pathlib import Path

from app.importing.staging_repair import Access, predict_move


def live_env(tmp_path: Path, rw=True, ids=True):
    env = {"REPLAY_LIVE_MOUNTS": json.dumps([{"Type": "volume", "Destination": str(tmp_path),
                                              "RW": rw}])}  # fmt: skip
    if ids:
        st = os.stat(tmp_path)
        env["REPLAY_LIVE_IDS"] = f"PUID={st.st_uid} PGID={st.st_gid}"
    return env


def plan_for(tmp_path: Path):
    books = tmp_path / "books"
    (books / "ebooks").mkdir(parents=True)
    books.chmod(0o755)
    return {"library": str(books / "ebooks"), "target": str(books / ".book-search-staging"),
            "action": f"move staging to {books / '.book-search-staging'}"}  # fmt: skip


def test_live_rw_owner_writable_predicts_move(tmp_path):
    plan = plan_for(tmp_path)
    verdict, why = predict_move(plan, Access.from_replay_env(live_env(tmp_path)))
    assert verdict == "MOVE", why
    assert "drwxr-xr-x" in why and "(owner)" in why and "read-write in the live" in why


def test_live_read_only_mount_predicts_no_move(tmp_path):
    plan = plan_for(tmp_path)
    verdict, why = predict_move(plan, Access.from_replay_env(live_env(tmp_path, rw=False)))
    assert verdict == "NO MOVE" and "read-only" in why


def test_mode_without_write_for_live_user_predicts_no_move(tmp_path):
    plan = plan_for(tmp_path)
    env = live_env(tmp_path, ids=False)
    st = os.stat(tmp_path)
    env["REPLAY_LIVE_IDS"] = f"PUID={st.st_uid + 4242} PGID={st.st_gid + 4242}"  # others: r-x
    verdict, why = predict_move(plan, Access.from_replay_env(env))
    assert verdict == "NO MOVE" and "(others)" in why


def test_missing_live_facts_is_unknown_never_no_move(tmp_path):
    plan = plan_for(tmp_path)
    for env in ({}, live_env(tmp_path, ids=False), {"REPLAY_LIVE_MOUNTS": "not json"}):
        verdict, why = predict_move(plan, Access.from_replay_env(env))
        assert verdict == "UNKNOWN", (env, why)
        assert "REPLAY_LIVE" in why
