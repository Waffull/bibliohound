"""Readable summaries of bounded release selection, retaining candidate evidence."""

from collections import Counter


def rejection_reasons(payload):
    decisions = payload.get("decisions", [])
    inspected = [item for item in decisions if item.get("inspected")]
    counts = Counter(
        reason
        for item in inspected or decisions
        for reason in dict.fromkeys(item.get("reasons", []))
    )
    return [reason for reason, _ in counts.most_common(3)]


def release_note(fields, today=None):
    """T35: when nothing was found because the book is new or not out yet, say so."""
    from datetime import UTC, datetime, timedelta

    from app.domain.release_dates import release_facts

    day, _, coming = release_facts(fields)
    today = today or datetime.now(UTC).date()
    if day and day > today:
        return f"This book is not out yet (release date {day.isoformat()}); search starts then."
    if day and day >= today - timedelta(days=30):
        return (
            f"This book came out on {day.isoformat()}; sources often take a few weeks to "
            "carry a new book. Automatic search will retry."
        )
    if coming and day is None:
        return "This book is not out yet and has no release date; search starts once it does."
    return None


def no_release_message(payload):
    if not payload.get("decisions"):
        if note := payload.get("release_note"):
            return "Search found no releases. " + note
        return "No releases were found on this search page. Try another search or source."
    decisions = payload.get("decisions", [])
    listed = [
        f"{item.get('title') or 'Untitled release'} ({'; '.join(item['reasons'])})"
        for item in decisions[:5]
        if item.get("reasons")
    ]
    if listed:
        # Each candidate with the plain reason it was rejected.
        more = f" and {len(decisions) - 5} more" if len(decisions) > 5 else ""
        return "No release qualified for automatic download: " + ", ".join(listed) + more
    reasons = rejection_reasons(payload)
    summary = "No release qualified for automatic download."
    if reasons:
        summary += " " + "; ".join(reasons)
    return summary
