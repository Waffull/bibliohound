"""The sole permitted library/staging overlap is our reserved hidden child."""

from pathlib import Path

STAGING_NAME = ".book-search-staging"
ROOT_MARKER = ".book-search-root"


def overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def unsafe_staging(library: Path, staging: Path) -> bool:
    return overlaps(library, staging) and staging != library / STAGING_NAME


def unsafe_roots(source: Path, library: Path, staging: Path) -> bool:
    return (
        overlaps(source, library) or overlaps(source, staging) or unsafe_staging(library, staging)
    )


def check_library_layout(roots: dict[str, Path], sources: dict[str, Path], staging: Path):
    """Explain the actual conflicting locations; folder names have no media meaning."""
    for key, root in roots.items():
        for source_key, source in sources.items():
            if overlaps(root, source):
                raise ValueError(
                    f'Library folder "{key}" ({root}) overlaps download folder '
                    f'"{source_key}" ({source}). Choose separate locations or correct '
                    "the download path mapping in Settings → Download clients. "
                    "Also check BOOK_IMPORT_SOURCES if configured."
                )
        if unsafe_staging(root, staging):
            raise ValueError(
                f'Staging folder {staging} overlaps library folder "{key}" ({root}). '
                f"Only its direct {STAGING_NAME} child may be used inside a library. "
                "Check BOOK_IMPORT_STAGING_ROOT if configured."
            )
    for key, source in sources.items():
        if overlaps(source, staging):
            raise ValueError(
                f'Staging folder {staging} overlaps download folder "{key}" ({source}). '
                "Keep staging separate from downloads; check BOOK_IMPORT_STAGING_ROOT "
                "and the download path mapping."
            )


def library_relative(value: str) -> None:
    # Reserve this namespace even on case-insensitive media shares. Import and
    # combine targets/sources must never address journals or incomplete media.
    first = value.split("/", 1)[0].casefold()
    if first == STAGING_NAME.casefold() or first.startswith(ROOT_MARKER):
        raise ValueError(
            "The private staging folder and root identity marker are reserved; "
            "choose a library item path"
        )


def check_staging_backend(kind: str, library: Path, staging: Path, *, watcher_enabled=None) -> None:
    # T39: Grimmory's watcher stays on; a stored or reported "off" never allows
    # staging inside a Grimmory library. ``watcher_enabled`` is kept for callers.
    del watcher_enabled
    if overlaps(library, staging) and kind != "audiobookshelf":
        # T37: Grimmory's folder watcher stays on; staging belongs outside the
        # library on the same share, so each finished book moves in with one rename.
        raise ValueError(
            "BiblioHound's staging folder is inside this Grimmory library; BiblioHound moves "
            "staging beside the library on the same share, and the import continues after that."
        )
