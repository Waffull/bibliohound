"""Item 3 (2026-12-14): only files that are provably gone count as gone."""

import os

import pytest

from app.importing import missing_files
from app.importing.missing_files import MISSING, PRESENT, UNKNOWN, describe, source_state


def single(root, relative="book.epub"):
    return {"source_path": str(root), "relative_path": relative, "source_kind": "file"}


def folder(root, relative="Release", files=("book.epub",)):
    return {
        "source_path": str(root),
        "relative_path": relative,
        "files": [{"path": path} for path in files],
    }


def test_single_file_present_then_gone(tmp_path):
    (tmp_path / "book.epub").write_bytes(b"x")
    assert source_state(single(tmp_path)) == PRESENT
    (tmp_path / "book.epub").unlink()
    assert source_state(single(tmp_path)) == MISSING
    assert "files gone from" in describe(single(tmp_path))


def test_folder_release_needs_every_book_file(tmp_path):
    release = tmp_path / "Release"
    release.mkdir()
    for name in ("book.epub", "cover.jpg", "book.nfo"):
        (release / name).write_bytes(b"x")
    snapshot = folder(tmp_path, files=("book.epub", "cover.jpg", "book.nfo"))
    assert source_state(snapshot) == PRESENT
    (release / "cover.jpg").unlink()  # an extra file going does not matter
    (release / "book.nfo").unlink()
    assert source_state(snapshot) == PRESENT
    (release / "book.epub").unlink()
    assert source_state(snapshot) == MISSING
    for name in release.iterdir():
        name.unlink()
    release.rmdir()  # the whole release folder removed
    assert source_state(snapshot) == MISSING


def test_unmounted_download_folder_is_never_gone(tmp_path):
    snapshot = single(tmp_path / "not-mounted")
    assert source_state(snapshot) == UNKNOWN
    assert "not mounted here" in describe(snapshot)
    (tmp_path / "file-not-folder").write_bytes(b"x")
    assert source_state(single(tmp_path / "file-not-folder")) == UNKNOWN


@pytest.mark.parametrize("snapshot", [None, {}, {"source_path": "/downloads"}])
def test_incomplete_snapshot_is_unknown(snapshot):
    assert source_state(snapshot) == UNKNOWN


def test_permission_problems_are_unknown(tmp_path, monkeypatch):
    (tmp_path / "book.epub").write_bytes(b"x")
    real_stat = os.stat

    def denied(path, *args, **kwargs):
        if str(path).endswith("book.epub"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(missing_files.os, "stat", denied)
    assert source_state(single(tmp_path)) == UNKNOWN
    assert "cannot be read here" in describe(single(tmp_path))

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(missing_files.os, "stat", real_stat)
    monkeypatch.setattr(missing_files.os, "listdir", unreadable)
    (tmp_path / "book.epub").unlink()
    assert source_state(single(tmp_path)) == UNKNOWN  # an unreadable folder proves nothing


@pytest.mark.parametrize("relative", ["book.epub", "books/Honoured Enemy - Raymond E. Feist.epub"])
def test_one_file_state_follows_the_download_rule(tmp_path, relative):
    """T16-2 (2026-12-17; live: Honoured Enemy): the replay's per-file line said
    "no longer in the download folder" for a single-file download in a category folder
    that was there. Each file's state now uses the files-gone rule."""
    name = relative.rsplit("/", 1)[-1]
    source = tmp_path / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"x")
    snapshot = single(tmp_path, relative)
    assert missing_files.file_path(snapshot, name) == source
    assert missing_files.file_state(snapshot, name) == PRESENT == source_state(snapshot)
    source.unlink()
    assert missing_files.file_state(snapshot, name) == MISSING == source_state(snapshot)


def test_one_file_in_a_folder_release(tmp_path):
    release = tmp_path / "Release"
    release.mkdir()
    (release / "book.epub").write_bytes(b"x")
    snapshot = folder(tmp_path)
    assert missing_files.file_state(snapshot, "book.epub") == PRESENT
    (release / "book.epub").unlink()
    assert missing_files.file_state(snapshot, "book.epub") == MISSING
    assert missing_files.file_state({**snapshot, "source_path": str(tmp_path / "no")}, "x") == (
        UNKNOWN
    )
