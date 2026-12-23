"""Every automatic import hold says the stage, the exact reason and the fix (0.9.3)."""

import pytest

from app.domain.plain_messages import problem
from app.importing.hold_reasons import STAGES, explain, message, with_detail

# Every hold text the automatic import path can record today: its own checks, the
# file matcher, the content checks and the deeper validators it calls
# (download_reviews.py, planning.py, starting.py, catalog_resolution.py).
KNOWN = {
    "The downloaded files are no longer in the download folder": "download",
    "Automatic import retries stopped": "processing",
    "File inspection retries stopped": "processing",
    "File inspection failed; open file review to correct it": "processing",
    "File evidence changed": "processing",
    "Some media could not be inspected": "processing",
    "Some files have not passed content inspection": "processing",
    "This collection exceeds the automatic review limit": "processing",
    "Catalog lookup failed; use file review": "import",
    "Catalog lookup authority or evidence changed; review this import": "import",
    "Catalog lookup authority or identity changed; review this import": "import",
    "Lookup authority or evidence changed": "import",
    "Automatic metadata lookup is disabled": "import",
    "The release is labelled as partial content": "download",
    "A file is labelled as partial content": "download",
    "The release is one part of a book released in parts; review it before importing": "download",
    "This audio filename identifies one part of a larger recording": "download",
    "This audio file may be one part of a larger recording": "download",
    "This ebook grouping needs completeness review": "download",
    "This audio format needs completeness review": "download",
    "Inspected files differ from the completed release; review its contents": "download",
    "This release was rejected; review its replacement download": "download",
    "The completed download mapping changed; reconcile its file location": "download",
    "Download mapping changed; inspect and plan again": "download",
    "Verify this client's download folder for the library before importing": "download",
    "The completed source is outside this automatic import route": "download",
    "No catalog edition of this format matches. "
    "Search for the book and add an edition from the file": "import",
    "Possible catalog matches need review; title similarity is not an edition identifier": (
        "import"
    ),
    "The identifier appears on multiple catalog versions; review the match": "import",
    "Too many possible versions; narrow the match manually": "import",
    "Several file groups could satisfy this book; review their versions and grouping": "import",
    "No matching book files; review download": "import",
    "Embedded title is missing or differs": "import",
    "Embedded authors are missing or differ": "import",
    "Files disagree about title": "import",
    "The files name a different book": "import",
    "The files name a different author": "import",
    "An embedded edition identifier is invalid": "import",
    "Multiple edition identifiers require review": "import",
    "Too many identifier assertions; review this collection": "import",
    "Catalog identifiers do not support all embedded assertions": "import",
    "Abridgment metadata needs review": "import",
    "Embedded narrator is missing or differs from the selected recording": "import",
    "Embedded abridgment is missing or differs from the selected recording": "import",
    "Inspected audio does not confirm every required narrator": "import",
    "This recording does not confirm every required narrator": "import",
    "This recording does not satisfy the abridgment requirement": "import",
    "This version does not satisfy the requested medium or language": "import",
    "The files use a different language": "import",
    "Select the edition or recording requested by this member": "import",
    "Select the requested edition or recording for this book": "import",
    "The selected catalog version changed; review it before importing": "import",
    "Resolve this version's metadata conflict before mapping files": "import",
    "Choose a catalog version belonging to the selected book": "import",
    "Catalog version and inspected medium differ": "import",
    "Collection files are mapped to a different reviewed book": "import",
    "Collection files do not form the reviewed recording; review book grouping": "import",
    "Collection files were not mapped to a reviewed book recording": "import",
    "Additional collection titles need an authorized acquisition scope": "import",
    "Confirm the complete collection and every selected contained book": "import",
    "File groups changed; review their current membership before planning": "import",
    "File groups changed after this plan; save a new reviewed plan": "import",
    "Inspection changed; review the current files": "import",
    "File grouping changed": "import",
    "Catalog matching evidence changed; refresh and review this group": "import",
    "Automatic import approval changed; review this import": "library",
    "Automatic imports are turned off for this library folder. An administrator can turn "
    "them on in Settings → Libraries.": "library",
    "The administrator who approved automatic imports for this library folder is no longer "
    "an active administrator. An administrator must approve them again in Settings → "
    "Libraries.": "library",
    "Automatic import route needs verification and renewed approval": "library",
    "Choose an enabled destination for each medium": "library",
    "This destination needs different folder names; select it and save a new plan": "library",
    "Verify local folder access and library settings before importing": "library",
    "Use the destination selected for this acquisition": "library",
    "Publication is paused for recovery": "library",
    "Download review is paused for recovery": "library",
    "The request was withdrawn; review its acquisition before importing": "library",
    "This request is no longer missing the selected media": "library",
    "The requester no longer has access to this library": "library",
    "The requesting account needs attention before import": "library",
    "No authorized book in this transfer currently needs import": "library",
    "No authorized missing target remains for this book": "library",
    "This book is outside the reviewed transfer scope": "library",
    "The assigned administrator no longer has import access": "library",
    # Copy step and library confirmation (import entries).
    "Completed-download directory identity changed": "import",
    "Completed-download folder identity changed (pack: inode 11 -> 12)": "import",
    "Source identity or size changed since inspection (book.epub: size 10 -> 12)": "import",
    "Source bytes changed since inspection (book.epub)": "import",
    "Grimmory has not detected the expected item; check the saved folder mapping": "library",
}


@pytest.mark.parametrize("reason,stage", KNOWN.items())
def test_every_known_hold_has_a_stage_and_a_specific_fix(reason, stage):
    record = explain(reason)
    assert record["stage"] == stage, record
    assert record["code"] != "needs-review", record
    assert record["reason"] and ";" not in record["reason"]
    assert record["fix"] and record["fix"][0].isupper()
    text = message(record)
    assert text.startswith(f"Stopped at {stage}: ")
    assert problem(text) is None, (text, problem(text))  # one plain sentence (T38)
    assert len(text) <= 300


def test_unknown_reasons_still_say_stage_and_fix():
    record = explain("Something new went wrong")
    assert record["stage"] in STAGES and record["code"] == "needs-review"
    assert message(record) == (
        "Stopped at import: Something new went wrong; open the download in file "
        "review, check the files, and import or reject them."
    )


def test_details_name_the_actual_files_and_values_and_long_text_is_cut():
    record = with_detail(
        explain("Embedded title is missing or differs"),
        'files: Moreau.epub; file title: "The Island of Dr. Moreau"; '
        'requested: "The Island of Doctor Moreau" by H. G. Wells',
        files=["Moreau.epub"],
    )
    assert '"The Island of Dr. Moreau"' in record["reason"]
    assert record["details"]["files"] == ["Moreau.epub"]
    long = with_detail(explain("No matching book files"), "files: " + "x.epub, " * 80)
    text = message(long)
    # T38: the sentence leaves the names and values to Details; the record keeps them.
    assert "x.epub" not in text and problem(text) is None
    assert len(long["reason"]) > 300  # the full text stays in the record


def test_details_in_brackets_keep_their_own_punctuation():
    record = explain(
        "Source bytes changed since inspection "
        "(books/ebooks/The Island of Dr. Moreau - Wells (Signet).epub); review it"
    )
    assert record["reason"].endswith("Wells (Signet).epub)"), record
