"""T15-6 (2026-12-16; live: Dark Age): copies of one book in one download."""

from types import SimpleNamespace

from app.importing.automatic import same_book_copies

WORK, OTHER_WORK, V1, V2 = "work", "other-work", "edition-1", "edition-2"


def choice(key, version=V1, work=WORK):
    return SimpleNamespace(group_key=key, work_id=work, version_id=version)


def run(choices, contents):
    group_files = {key: [path] for key, (path, _) in contents.items()}
    files = {path: {"path": path, "sha256": digest} for path, digest in contents.values()}
    return same_book_copies(choices, group_files, files)


def test_same_edition_keeps_the_plain_file_name():
    kept, skipped = run(
        [choice("b"), choice("a")],
        {"a": ("Dark Age.1.epub", "x"), "b": ("Dark Age.epub", "y")},
    )
    assert [item.group_key for item in kept] == ["b"]
    assert [item["group_key"] for item in skipped] == ["a"]
    assert "same edition" in skipped[0]["reason"] and "Dark Age.epub" in skipped[0]["reason"]


def test_identical_files_matched_to_different_editions_import_once():
    kept, skipped = run(
        [choice("a", V1), choice("b", V2)],
        {"a": ("Book.epub", "same"), "b": ("Book (copy).epub", "same")},
    )
    assert [item.group_key for item in kept] == ["a"]
    assert "identical file" in skipped[0]["reason"]


def test_different_editions_with_different_files_are_left_for_review():
    kept, skipped = run(
        [choice("a", V1), choice("b", V2)],
        {"a": ("Book.epub", "one"), "b": ("Book (2nd ed).epub", "two")},
    )
    assert {item.group_key for item in kept} == {"a", "b"} and not skipped


def test_other_books_are_untouched():
    kept, skipped = run(
        [choice("a"), choice("b"), choice("c", "other-edition", OTHER_WORK)],
        {"a": ("Book.epub", "1"), "b": ("Book.1.epub", "2"), "c": ("Other.epub", "3")},
    )
    assert {item.group_key for item in kept} == {"a", "c"}
    assert [item["group_key"] for item in skipped] == ["b"]


def test_one_group_is_never_skipped():
    kept, skipped = run([choice("a")], {"a": ("Book.epub", "1")})
    assert [item.group_key for item in kept] == ["a"] and not skipped
