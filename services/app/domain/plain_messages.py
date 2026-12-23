"""the plain-message rule (named check since T37): every message a member or administrator sees
is one plain sentence: the stage that stopped it, why, and what happens next or what to do.
Technical detail (release names, check names, counts of reasons) goes in Details and logs."""

import re

from app.brand import current_name

_SENTENCE_END = re.compile(r"[.!?](?:\s+|$)(?=[A-Z\"(]|$)")
_TECHNICAL = (
    (re.compile(r"\band \d+ more\b"), "lists releases ('and N more')"),
    (re.compile(r"\b[A-Z][A-Za-z]+(?:Error|Exception)\b"), "names an error class"),
    (re.compile(r"\bName check:|\bNo release qualified for automatic download:"), "check names"),
    (re.compile(r"errno|Traceback|sha256|\bUUID\b"), "internal detail"),
)


def problem(text: str | None) -> str | None:
    """Why ``text`` is not one plain sentence, or None."""
    text = (text or "").strip()
    if not text:
        return "empty"
    for pattern, why in _TECHNICAL:
        if pattern.search(text):
            return why
    ends = len(_SENTENCE_END.findall(text))
    if ends > 1:
        return f"{ends} sentences"
    if len(text) > 300:
        return "longer than 300 characters"
    return None


# T38: stored text from any build is rewritten to one plain,
# actionable sentence; the original goes to Details (stored beside it) and the log.
_KNOWN = (
    # The maintainer's decision: Grimmory's folder watcher stays on. Never advise turning it off.
    (
        re.compile(r"watcher", re.I),
        "BiblioHound's staging folder is inside the Grimmory library; BiblioHound moves staging "
        "beside the library on the same share, and the import continues after that.",
    ),
    (
        re.compile(r"staging folder .* inside this Grimmory library", re.I),
        "BiblioHound's staging folder is inside the Grimmory library; BiblioHound moves staging "
        "beside the library on the same share, and the import continues after that.",
    ),
    (
        re.compile(r"^No release qualified for automatic download", re.I),
        "No release could be downloaded automatically yet; the book will be searched again.",
    ),
    (
        re.compile(r"^Name check:|title and author", re.I),
        "The downloaded files do not clearly name this book, so an administrator needs to "
        "check them before they are imported.",
    ),
    (
        re.compile(r"\b[A-Z][A-Za-z]+(?:Error|Exception)\b|errno|Traceback"),
        "The import stopped on an error; an administrator can see the details and retry it.",
    ),
)


_STARTERS = {"it", "its", "the", "this", "that", "these", "a", "an", "no", "not", "check",
             "then", "try", "retry", "wait", "choose", "open", "add", "remove", "save", "see",
             "nothing", "every", "each", "one", "another", "please", "review", "use",
             "and", "but", "so", "if", "when", "after", "before", "until", "now",
             "next"}  # fmt: skip


def plain(text: str | None) -> tuple[str, str | None]:
    """(one plain sentence, the original as Details or None when it was already plain)."""
    original = current_name((text or "").strip())
    if not problem(original):
        return original, None
    for pattern, sentence in _KNOWN:
        if pattern.search(original):
            return sentence, original
    # T39: short sentences joined into one keep their meaning ("Wanted. It is searched for
    # and downloaded automatically." -> "Wanted; it is searched for ..."), where cutting to
    # the first sentence would leave "Wanted.".
    pieces = [p.strip() for p in re.split(r"(?<=[.!?])\s+(?=[A-Z])", original) if p.strip()]
    if 1 < len(pieces) <= 3:

        def lower(p):  # a name ("Grimmory", "BiblioHound") keeps its capital
            word = p.split(" ", 1)[0]
            return p[0].lower() + p[1:] if word.lower() in _STARTERS else p

        joined = (
            "; ".join((p if i == 0 else lower(p)).rstrip(".!?") for i, p in enumerate(pieces)) + "."
        )
        if not problem(joined):
            return joined, original
    # The first sentence, without bracketed technical tails, when that alone is plain.
    first = re.split(r"(?<=[.!?])\s+(?=[A-Z\"(])", original, maxsplit=1)[0]
    first = re.sub(r"\s*\((?:[^()]*?(?:checked|not rechecked|errno|code|id)[^()]*)\)", "", first)
    first = re.sub(r"[;:]\s*(?:and \d+ more|[^;:]*\b[A-Z][A-Za-z]+Error\b.*)$", "", first).strip()
    if first and not first.endswith((".", "!", "?")):
        first += "."
    if first and not problem(first):
        return first, original
    return (
        "This step is waiting for an administrator; the details explain what to check.",
        original,
    )


# T41: what a member reads for a held request: one plain
# sentence saying what happens next. The stage, reason and fix are for administrators;
# a member sees them only as Details.
_MEMBER_NEXT = {
    "approval-changed": "Downloaded; it is added to the library automatically once the "
    "library's folder check passes again.",
    "destination": "Downloaded; it is added to the library once an administrator has "
    "checked the library folder.",
    "library": "Downloaded; an administrator has been told and finishes adding it to the library.",
    "import": "Downloaded; an administrator checks the files before they are added to the library.",
    "processing": "Downloaded; the files are being checked, and an administrator is told "
    "if they need attention.",
    "download": "The download stopped; an administrator has been told, and it is retried "
    "or replaced.",
    "search": "No suitable release yet; the book is searched for again automatically.",
}


def member_next(stage: str | None, code: str | None) -> str:
    """The one sentence a member sees for a hold at ``stage`` with reason ``code``."""
    return (
        _MEMBER_NEXT.get(code or "")
        or _MEMBER_NEXT.get(stage or "")
        or ("This request is waiting for an administrator, who has been told.")
    )


async def planned(db) -> list[dict]:
    """T39: every stored message a person sees, with the text they see
    after the rewrite pass. Read-only: the replay checks the plain-message rule against
    ``seen``; ``rewrite_stored`` writes exactly these. Each row: kind, id, row, column,
    stored, seen, original (Details, or None when the stored text stays), keep (where
    Details go), and why when the text is refreshed rather than reworded."""
    from sqlalchemy import select

    from app.db.models import (
        AcquisitionReservation,
        AcquisitionTarget,
        AutomaticImport,
        ImportEntry,
        Operation,
    )
    from app.domain.acquisition import COMMITTED_MESSAGE, committed_message
    from app.importing import hold_reasons
    from app.importing.entry_holds import DESTINATION_TAKEN, OLD_IDENTITY_MESSAGES

    try:
        from app.importing.starting import MERGE_PENDING_MESSAGE
    except ImportError:  # pragma: no cover
        MERGE_PENDING_MESSAGE = None
    out = []

    def add(kind, row, stored, seen, original, keep=None, why=None):
        out.append({"kind": kind, "id": row.id, "row": row, "stored": stored, "seen": seen,
                    "original": original, "keep": keep, "why": why})  # fmt: skip

    # Messages other passes find by their exact text keep it until those passes ran.
    protected = {*DESTINATION_TAKEN, *OLD_IDENTITY_MESSAGES, MERGE_PENDING_MESSAGE} - {None}
    for entry in await db.scalars(
        select(ImportEntry).where(ImportEntry.state.in_(["held", "awaiting-library", "failed"]))
    ):
        if entry.message in protected:
            add("import", entry, entry.message, entry.message, None)
            continue
        seen, original = plain(entry.message)
        add("import", entry, entry.message, seen, original, "configuration")
    for row in await db.scalars(
        select(AutomaticImport).where(AutomaticImport.state.in_(["held", "failed", "importing"]))
    ):
        text = row.message
        record = (row.evidence or {}).get("hold")
        if record and row.state == "held" and problem(text):
            # A structured hold is reworded from its record (Details keep the values).
            try:
                text = hold_reasons.message(record)
            except (KeyError, TypeError):
                pass
        seen, original = plain(text)
        if original is None and text != row.message:
            original = row.message
        add("automatic import", row, row.message, seen, original, "evidence")
    for target in await db.scalars(
        select(AcquisitionTarget).where(AcquisitionTarget.state.not_in(["satisfied", "cancelled"]))
    ):
        reservation = (
            await db.get(AcquisitionReservation, target.reservation_id)
            if target.reservation_id
            else None
        )
        if reservation is not None and reservation.state == "committed":
            # The request's status follows the real stage (downloading, held, imported):
            # a status stored by an older build is refreshed, not kept.
            stage = await committed_message(db, reservation_id=reservation.id)
            if stage != target.message:
                add("request", target, target.message, stage, None,
                    why="status refreshed from the download and import stage")  # fmt: skip
                continue
        elif target.message == COMMITTED_MESSAGE:
            pass  # no committed release left: the next evaluation rewrites it
        seen, original = plain(target.message)
        add("request", target, target.message, seen, original)
    for operation in await db.scalars(
        select(Operation).where(
            Operation.status.in_(["held", "failed", "queued"]),
            Operation.kind.in_(
                # Selections are left alone: members see this build's computed sentence, and
                # request filters match their stored prefixes.
                ["organization.publish", "organization.automatic", "acquisition.download"]
            ),
        )
    ):
        seen, original = plain(operation.message)
        add("operation", operation, operation.message, seen, original, "payload")
    return out


async def rewrite_stored(db) -> int:
    """Rewrite every stored message a person sees that is not one plain sentence (and
    refresh request statuses stored by older builds): exactly what ``planned`` shows."""
    import logging

    log = logging.getLogger(__name__)
    changed = 0
    for item in await planned(db):
        row, seen, original = item["row"], item["seen"], item["original"]
        if seen == item["stored"]:
            continue
        row.message = seen
        if original is not None and item["keep"]:
            column = item["keep"]
            setattr(row, column, {**(getattr(row, column) or {}), "message_details": original})
        log.info("Message for %s %s now: %s; was: %s", type(row).__name__, row.id, seen,
                 item["stored"])  # fmt: skip
        changed += 1
    return changed
