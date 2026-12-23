"""Title compatibility when authors and/or edition identifiers corroborate identity.

This is not a work key or a similarity search. Different primary titles and
content-bearing subtitles remain distinct, even when an identifier is shared.
"""

import re
from difflib import SequenceMatcher

from app.domain import word_forms
from app.domain.catalog_titles import display_title, distinct_work_subtitle, stripped_title

# Part of every library book's Hardcover match fingerprint (library_matching.evidence_hash):
# raising it retries each still-unmatched library book once under the current title rules.
# 5: the fork's word_forms rules (case D, items 5, 7 and 11), incl. #117's two-word titles
# without their leading article ("Fifteens" = "The Fifteens").
TITLE_MATCH_VERSION = 5
MAX_SEARCH_VARIANTS = 32


def title_search_variants(value):
    """Bounded connector spellings for candidate discovery, never work identity.

    Keep catalog display keys/indexes unchanged. Candidates still need author,
    edition and ambiguity checks; embedded initials such as AT&T stay literal.
    """
    value = display_title(value)
    found = {value, value.replace(" & ", " and "), value.replace(" and ", " & ")}
    # Inverted or omitted leading article: "time machine, the" / "the time machine".
    inverted = re.search(r",\s*(the|a|an)$", value)
    if inverted:
        rest = value[: inverted.start()].strip()
        found |= {rest, f"{inverted.group(1)} {rest}"}
    elif (article := value.split(" ", 1))[0] in word_forms.ARTICLES and len(article) > 1:
        found.add(article[1])
    # Abbreviated and written-out forms of single words ("dr." / "doctor").
    for title in sorted(found):
        variants = [""]
        for word in title.split(" "):
            bare = word.rstrip(".")
            group = (
                word_forms.abbreviations(bare) - {"and", "n"} if bare not in {"and", "n"} else set()
            )
            # Short forms are also tried with their period ("dr." as well as "dr").
            spellings = {word}
            if group - {bare}:
                spellings |= group | {form + "." for form in group if len(form) <= 4}
            variants = [
                f"{prefix} {choice}".strip()
                for prefix in variants
                for choice in sorted(spellings)
                if not choice.isdigit()
            ][:MAX_SEARCH_VARIANTS]
        found.update(variants)
        if len(found) >= MAX_SEARCH_VARIANTS:
            break
    return set(sorted(found, key=lambda item: (item != value, item))[:MAX_SEARCH_VARIANTS])


def words(value):
    """The title's words in one canonical form each (numbers as digits, one spelling)."""
    return [word_forms.canonical(word) for word in word_forms.words(word_forms.uninverted(value))]


def exact_title_key(value):
    """Word equality for evidence, retaining subtitles and edition qualifiers.

    This is not a persisted work key. Every written form of a word is the same word
    ("Dr." = "Doctor", "Colour" = "Color", "Twenty" = 20) and a leading article is
    optional, but subtitles and recording labels are never omitted.
    """
    return word_forms.key(value)


def same_title_words(left, right):
    """The same words in the same order, in any written form (see domain.word_forms)."""
    return word_forms.same_words(left, right)


# Item 5 (#79): a catalog title can end in a round-bracket alternate title or series
# label that files and release names leave out: "We Are Legion (We Are Bob)",
# "Leviathan Wakes (The Expanse, #1)". Content words, volume/part labels and bare
# numbers are never optional ("(Abridged)", "(Book 2)", "(Part 1)", "(1984)").
_CATALOG_NOTE = re.compile(r"^(?P<base>.*\S)\s*\((?P<note>[^()]+)\)\s*$")
_NOTE_CONTENT = re.compile(
    r"\b(?:summary|study guide|workbook|companion|abridged|unabridged|adaptation|"
    r"graphic novel|box set|boxed set|omnibus|sequel|prequel|dramati[sz]ed|retold|"
    r"young readers|translated|translation|translator['’]?s|collection|anthology|"
    r"excerpt|sample|preview|part|parts|volume|vol|edition|ed|novella|novelette|"
    r"short story|stories|tie-in|screenplay|script|play|poems|illustrated)\b",
    re.IGNORECASE,
)
_NOTE_SERIES = re.compile(
    r"^(?P<name>.*?[^\W\d_].*?)[\s,]*(?:#\s*|\b(?:book|bk|no\.?|number)\s+)"
    r"(?P<position>\d{1,3}(?:\.\d{1,2})?)$",
    re.IGNORECASE,
)


def catalog_title_base(value):
    """The catalog title without an optional trailing alternate title or series label.

    Returns None when the title has no such note. Only the catalog (requested) side may
    drop it: a file or release that adds a bracket is judged by its own rules.
    """
    found = _CATALOG_NOTE.match((value or "").strip())
    if not found:
        return None
    base, note = found.group("base").strip(" :-–—"), found.group("note").strip()
    if not base or not re.search(r"[^\W\d_]", base) or _NOTE_CONTENT.search(note):
        return None
    if re.search(r"\d", note):
        series = _NOTE_SERIES.match(note)
        # A series label must name its series: "(Book 2)" alone is a volume label.
        name = series and re.sub(
            r"\b(?:the|a|an|series|saga|book|bk)\b", " ", series["name"], flags=re.I
        )
        if not series or not re.search(r"[^\W\d_]", name or ""):
            return None
    elif not re.search(r"[^\W\d_]", note):
        return None
    return base


def compatible_title(left, right, *, identified=False, allow_extra_subtitle=False):
    """Accept omitted descriptive subtitles; minor variants need a verified ID.

    Callers must separately check authors, language, edition and uniqueness.
    No fuzzy primary-title matching or conflicting volume numbers is allowed.
    ``left`` is the file or release title, ``right`` the catalog (requested) title.
    """
    if _title_matches(left, right, identified, allow_extra_subtitle):
        return True
    # Item 5: the catalog title's optional alternate title or series label is omitted.
    # The note already is the catalog's subtitle, so a file subtitle is never extra here.
    base = catalog_title_base(stripped_title(right or ""))
    return base is not None and _title_matches(left, base, False, False)


def _title_matches(left, right, identified, allow_extra_subtitle):
    left, right = (word_forms.uninverted(stripped_title(value or "")) for value in (left, right))
    if not left or not right:
        return False
    # Every written form of the same words, in order; a missing colon is punctuation.
    if word_forms.same_words(left, right):
        return True
    if distinct_work_subtitle(left) or distinct_work_subtitle(right):
        return False
    a, _, sub_a = left.partition(":")
    b, _, sub_b = right.partition(":")
    if not word_forms.same_words(a, b):
        return False
    if not sub_a or not sub_b:
        return not sub_a or identified or allow_extra_subtitle
    if word_forms.same_words(sub_a, sub_b):
        return True
    x, y = words(sub_a), words(sub_b)
    if not identified or min(len(x), len(y)) < 8:
        return False
    # Numbers and negative/edition qualifiers can change meaning despite a
    # near-identical long subtitle. They must never disappear in fuzzy matching.
    # "no" is stored as its canonical form "number" (domain.word_forms).
    significant = {"no", "number", "not", "without", "with", "abridged", "unabridged", "revised"}

    def sensitive(tokens):
        return {v for v in tokens if any(c.isdigit() for c in v) or v in significant}

    if sensitive(x) != sensitive(y):
        return False
    return (
        len(set(x) & set(y)) / max(len(set(x)), len(set(y))) >= 0.8
        and SequenceMatcher(None, " ".join(x), " ".join(y), autojunk=False).ratio() >= 0.92
    )


# A trailing bracket, or ": ... Edition" / " - ... Edition", that names a publisher,
# format or edition rather than different content (#79, case D). Content-changing
# words (summary, study guide, abridged, volume, adaptation...) are never removed.
_QUALIFIER_WORDS = (
    r"editions?|ed\.?|classics?|illustrated|annotated|unabridged|complete|kindle|e-?book|"
    r"epub|mobi|azw3?|pdf|retail|deluxe|collector['’]?s|anniversary|revised|expanded|"
    r"updated|large print|introduction|notes|"
    r"penguin|vintage|signet|bantam|dover|wordsworth|everyman['’]?s|modern library|"
    r"world['’]?s|norton|amazonclassics|gutenberg|standard ebooks|public domain"
)
_CONTENT_WORDS = (
    r"summary|study guide|workbook|companion|abridged(?<!unabridged)|adaptation|graphic novel|"
    r"box set|omnibus|volume|vol\.?|part|book\s*\d|sequel|dramati[sz]ed|retold|young readers|"
    r"translated|translation|translator['’]?s"
)
_QUALIFIER = re.compile(
    r"(?:\s*[\(\[]([^\(\)\[\]]*)[\)\]]|\s*(?::|\s-)\s*([^:]*\bedition))\s*$", re.IGNORECASE
)


def without_edition_qualifiers(value):
    """The title without trailing publisher/format/edition labels, or unchanged."""
    title = (value or "").strip()
    while match := _QUALIFIER.search(title):
        label = match.group(1) if match.group(1) is not None else match.group(2)
        if not re.search(rf"\b(?:{_QUALIFIER_WORDS})\b", label, re.IGNORECASE) or re.search(
            rf"\b(?:{_CONTENT_WORDS})\b", label, re.IGNORECASE
        ):
            break
        title = title[: match.start()].rstrip(" :-")
    return title or (value or "")


# T25-2 (2026-12-19): a requested title that is itself a collection.
_COLLECTION_NOUN = re.compile(
    r"\b(?:saga|trilogy|duology|tetralogy|quartet|quintet|series|cycle|chronicles|sequence|"
    r"collection|omnibus|box(?:ed)?\s+set|bundle|complete\s+works)\b",
    re.IGNORECASE,
)
# Collection words that never change which collection it is, on the collection itself:
# "4-book Bundle", "Box Set", "Omnibus", "Collection", "Complete", "Trilogy",
# "Books 1-4". A range counts only from book 1 ("Books 2-3" is part of it).
_COLLECTION_LABEL = re.compile(
    r"\b(?:the\s+)?(?:complete|collected|entire|whole)\b"
    r"|\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten)[\s-]*(?:books?|volumes?|novels?)"
    r"(?:\s+(?:in\s+one|bundle|box(?:ed)?\s+set|set|collection|omnibus))?\b"
    r"|\b(?:books?|bks?|vols?\.?|volumes?|novels?|#)\s*1\s*(?:-|–|to|through|&|and)\s*\d+\b"
    r"|\b(?:box(?:ed)?\s+set|bundle|omnibus(?:\s+edition)?|collection|anthology|"
    r"trilogy|duology|tetralogy|quartet|quintet|series|saga|cycle|set)\b",
    re.IGNORECASE,
)


def _collection_words(value):
    text = _COLLECTION_LABEL.sub(" ", value or "")
    words = re.findall(r"[^\W_]+", text.casefold().replace("&", " and "))
    return " ".join(word for word in words if word not in {"the", "a", "an"})


def collection_title_agrees(value, work_title):
    """The requested collection under its own edition labels: "The Serpentwar Saga 4-book
    Bundle" for "The Serpentwar Saga". Only when the request names a collection, the rest
    of the words are the same, and no range starts after book 1."""
    if not value or not work_title or not _COLLECTION_NOUN.search(work_title):
        return False
    # The file must call itself a collection too: "The Dark Tower" alone is book 7 of
    # "The Dark Tower Series", not the series.
    if not _COLLECTION_LABEL.search(value):
        return False
    if re.search(
        r"\b(?:books?|bks?|vols?\.?|volumes?|novels?|#)\s*(?:[2-9]|\d{2,})\s*(?:-|–|to|&|and)",
        value,
        re.IGNORECASE,
    ):
        return False
    left, right = _collection_words(value), _collection_words(work_title)
    return bool(right) and left == right


def request_title_agrees(value, work_title, **options):
    """A file or release title names the requested book, ignoring edition labels."""
    if compatible_title(value, work_title, **options):
        return True
    left, right = without_edition_qualifiers(value), without_edition_qualifiers(work_title)
    if (left, right) != (value, work_title) and compatible_title(left, right, **options):
        return True
    return collection_title_agrees(value, work_title)
