"""One book under several catalog records (T44).

Lists, follows, Quick add and library syncs each store their own record of a book, so one
book often has several ("The Infinite Extent" twice, "Dungeon Crawler Carl" seven times).
Three answers to that live here, all built on one rule - the same title and author, and no
conflicting series number, language or part - and none of them on a book's name:

* requests: records that are one book are searched once and share one download;
* new records: before a private copy is stored, a record its owner can already use is taken;
* existing records: they are merged with the ordinary, journaled work merge, only where no
  user's private record becomes the one other people see.

A collection or box set is never one book with a single volume.
"""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select

from app.db.models import (
    AcquisitionIntent,
    AcquisitionReservation,
    AcquisitionTarget,
    AssetContains,
    CatalogSeries,
    LibraryAsset,
    ListObservation,
    ListSubscription,
    ProviderCache,
    SeriesMembership,
    User,
    Version,
    Work,
    WorkMetadataSource,
)
from app.domain import book_match as bm
from app.domain.book_identity import _main_key, series_in_title
from app.domain.book_identity import same_book as same_record
from app.domain.collection_books import is_collection, series_key
from app.domain.work_graph import canonical_map, canonical_work, family_ids

log = logging.getLogger(__name__)

CANDIDATE_LIMIT = 50
ACTIVE_RESERVATIONS = ("planned", "selected", "committed")

_PART = re.compile(r"\b(?:part|pt|volume|vol|book|bk|episode)\.?\s*#?\s*(\d{1,3}(?:\.\d)?)\b", re.I)


def _number(value) -> str | None:
    try:
        return str(float(str(value).strip())).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return None


def _part(title: str) -> str | None:
    """The number of "Part 2" or "Book 2" in a title that names no series with it."""
    if series_in_title(title):
        return None
    found = _PART.search(title or "")
    return _number(found.group(1)) if found else None


def _titles_agree(a, b) -> bool:
    """Neither title says something that makes it another book than the other."""

    def collection(work):
        # "Red Rising (Red Rising Saga, #1)" is one volume; only its label names the saga.
        named = series_in_title(work.title or "")
        return is_collection(Work(title=named[2]) if named else work)

    if collection(a) != collection(b):
        return False
    left, right = _part(a.title), _part(b.title)
    # "Book 1" beside no number is the usual label of a first book; "Part 2" is not.
    return left == right or {left, right} == {None, "1"}


def _known_languages_agree(a, b) -> bool:
    left, right = bm.lang_code(a.language), bm.lang_code(b.language)
    return not left or not right or left == right


async def series_numbers(db, work_ids) -> dict[UUID, dict[str, set[str]]]:
    """Each book's own series numbers, from every record of its merged family."""
    roots = list(dict.fromkeys(work_ids))
    found: dict[UUID, dict[str, set[str]]] = {root: defaultdict(set) for root in roots}
    if not roots:
        return found
    from app.domain.series_sources import RECORD_VERSION, cache_key
    from app.domain.work_graph import canonical_families

    families = canonical_families(roots)
    origins = {
        origin: root
        for origin, root in await db.execute(select(families.c.origin_id, families.c.work_id))
    }

    def note(origin, name, position):
        number = _number(position)
        if name and number is not None and (key := series_key(name)):
            found[origins[origin]][key].add(number)

    for origin, name, snapshot in await db.execute(
        select(SeriesMembership.work_id, CatalogSeries.name, SeriesMembership.snapshot)
        .join(CatalogSeries, CatalogSeries.id == SeriesMembership.series_id)
        .where(SeriesMembership.work_id.in_(origins), SeriesMembership.present)
    ):
        snapshot = snapshot or {}
        note(origin, name, snapshot.get("position", snapshot.get("series_position")))
    for origin, snapshot in await db.execute(
        select(WorkMetadataSource.work_id, WorkMetadataSource.snapshot).where(
            WorkMetadataSource.work_id.in_(origins), WorkMetadataSource.accepted.is_(True)
        )
    ):
        entries = (snapshot or {}).get("series")
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                note(origin, entry.get("name"), entry.get("position", entry.get("sequence")))
    keys = {cache_key(origin): origin for origin in origins}
    for row in await db.scalars(select(ProviderCache).where(ProviderCache.key.in_(keys))):
        value = row.value or {}
        if value.get("version") == RECORD_VERSION:
            for name, position in value.get("series") or []:
                note(keys[row.key], name, position)
    for origin, title in await db.execute(select(Work.id, Work.title).where(Work.id.in_(origins))):
        if named := series_in_title(title or ""):
            note(origin, named[0], named[1])
    return found


def numbers_conflict(a: dict[str, set[str]], b: dict[str, set[str]]) -> bool:
    return any(a[key] and b.get(key) and not a[key] & b[key] for key in a)


def names_one_book(a, b) -> bool:
    """The title and author half of the rule for requests; the variant rules (Dr./Doctor,
    H.G./H. G., "Last, First") count as the same name, as they do for a library copy."""
    from app.domain.same_book import same_book

    return (
        (
            same_record(a.title, a.authors, a.language, b.title, b.authors, b.language)
            or same_book(a.title, a.authors, b.title, b.authors or [])
            or same_book(b.title, b.authors, a.title, a.authors or [])
        )
        and _known_languages_agree(a, b)
        and _titles_agree(a, b)
    )


async def one_book(db, work, others) -> list:
    """Those of ``others`` that are the same book as ``work`` (canonical records)."""
    named = [other for other in others if other.id == work.id or names_one_book(work, other)]
    if all(other.id == work.id for other in named):
        return named
    numbers = await series_numbers(db, [work.id, *(other.id for other in named)])
    return [
        other
        for other in named
        if other.id == work.id or not numbers_conflict(numbers[work.id], numbers[other.id])
    ]


# --- requests -----------------------------------------------------------------------------


async def requested_books(db, clause) -> list:
    """(request, current record) of every request matching ``clause``, oldest first."""
    mapping = canonical_map(select(AcquisitionIntent.work_id).where(clause))
    rows = await db.execute(
        select(AcquisitionIntent, Work)
        .join(mapping, mapping.c.origin_id == AcquisitionIntent.work_id)
        .join(Work, Work.id == mapping.c.work_id)
        .where(clause)
        .order_by(AcquisitionIntent.created_at, AcquisitionIntent.id)
    )
    return [(intent, work) for intent, work in rows]


async def twins_among(db, intent, rows) -> list:
    """The other requests in ``rows`` (see ``requested_books``) for the same book."""
    rows = [(row, other) for row, other in rows if row.id != intent.id]
    if not rows:
        return []
    work = await canonical_work(db, intent.work_id)
    same = {other.id for other in await one_book(db, work, {w.id: w for _, w in rows}.values())}
    return [row for row, other in rows if other.id in same]


async def request_twins(db, intent, clause) -> list:
    """Other requests, by any owner, for the same book under any record, oldest first."""
    return await twins_among(db, intent, await requested_books(db, clause))


async def _slots(db, intent) -> dict:
    """slot -> (target, reservation) of a request's still wanted targets."""
    rows = await db.execute(
        select(AcquisitionTarget, AcquisitionReservation)
        .join(AcquisitionReservation, AcquisitionReservation.id == AcquisitionTarget.reservation_id)
        .where(
            AcquisitionTarget.intent_id == intent.id,
            AcquisitionTarget.state == "wanted",
            AcquisitionReservation.state.in_(ACTIVE_RESERVATIONS),
        )
    )
    return {target.slot: (target, reservation) for target, reservation in rows}


def fills(rule: dict, other: dict) -> bool:
    """A release chosen for ``rule`` also satisfies ``other``."""
    from app.domain.acquisition import intersect_rules

    return intersect_rules(rule, other) == rule


async def _is_searching(db, intent) -> bool:
    from app.domain.wanted_research import _searching, _selecting

    return bool(
        await db.scalar(
            select(AcquisitionIntent.id).where(
                AcquisitionIntent.id == intent.id, _searching() | _selecting()
            )
        )
    )


async def covered_slots(db, intent) -> dict[str, AcquisitionIntent]:
    """The wanted slots of a request that another request for this book is already filling.

    That request is being searched, or its release is chosen or downloading, and what it
    asks for also satisfies this one. Its download fills both, so this one is not searched
    beside it. When the other ends without a book, nothing covers this request any more and
    the hourly job searches it as before.
    """
    from app.domain.wanted_research import _approved, _in_progress

    mine = await _slots(db, intent)
    if not mine:
        return {}
    found: dict[str, AcquisitionIntent] = {}
    for twin in await request_twins(db, intent, _approved() & _in_progress()):
        theirs = await _slots(db, twin)
        searching = await _is_searching(db, twin)
        for slot, (_, reservation) in mine.items():
            for _, other in theirs.values():
                if (
                    slot not in found
                    and (searching or other.state in {"selected", "committed"})
                    and fills(other.requirements, reservation.requirements)
                ):
                    found[slot] = twin
    return found


async def stricter_first(db, due: list) -> list:
    """Order a run so that, of several requests for one book, the one whose release
    satisfies the others is searched first."""
    waiting, ordered = list(due), []
    works = {row.id: await canonical_work(db, row.work_id) for row in due}
    while waiting:
        first = waiting.pop(0)
        mine = await _slots(db, first)
        for other in list(waiting):
            if works[other.id].id != works[first.id].id and not names_one_book(
                works[first.id], works[other.id]
            ):
                continue
            theirs = await _slots(db, other)
            if set(mine) <= set(theirs) and all(
                fills(theirs[slot][1].requirements, mine[slot][1].requirements)
                and theirs[slot][1].requirements != mine[slot][1].requirements
                for slot in mine
            ):
                waiting.remove(other)
                waiting.insert(0, first)
                first, mine = other, theirs
                break
        ordered.append(first)
    return ordered


# --- new records --------------------------------------------------------------------------


async def existing_record(db, owner, title, authors, *, provider=None, external_id=None):
    """A record ``owner`` can already use for this book, or None.

    Their own private record, a public one, or one made from a library they can see; never
    another user's private record, also not for an administrator. A record the same provider
    knows under another id is another book.
    """
    from app.domain.visibility import visible_work

    wanted = Work(title=title, authors=list(authors or []), language=None)
    main = _main_key(title or "")
    words = sorted(main.split(), key=len, reverse=True)
    if not words or not wanted.authors:
        return None
    rows = (
        await db.scalars(
            select(Work)
            .where(
                Work.redirect_to.is_(None),
                Work.title.ilike(f"%{re.sub(r'([%_])', r'\\\1', words[0])}%", escape="\\"),
                or_(*[Work.authors.contains([author]) for author in wanted.authors]),
                or_(
                    Work.catalog_public.is_(True),
                    Work.catalog_owner_id.is_(None),
                    Work.catalog_owner_id == owner.id,
                ),
                visible_work(owner),
            )
            .order_by(Work.created_at, Work.id)
            .limit(CANDIDATE_LIMIT)
        )
    ).all()
    named = [
        row
        for row in rows
        if not _kept_apart(row)
        # An unnamed language is not a match for a translation.
        and same_record(title, wanted.authors, None, row.title, row.authors, row.language)
        and _titles_agree(wanted, row)
    ]
    if not named:
        return None
    numbers = await series_numbers(db, [row.id for row in named])
    stated = series_in_title(title or "")
    if stated:
        own = {series_key(stated[0]): {_number(stated[1])}}
        named = [row for row in named if not numbers_conflict(own, numbers[row.id])]
    if external_id:
        ids = await provider_ids(db, [row.id for row in named])
        named = [
            row for row in named if ids[row.id].get(provider, {external_id}) == {str(external_id)}
        ]
        # An entry of a list or follow names its record too. Joining two entries here could not
        # be undone; the merge job can join them, and that can be.
        listed = await listed_ids(db, provider, [row.id for row in named])
        named = [row for row in named if not listed[row.id] or str(external_id) in listed[row.id]]
    facts = await lead_facts(db, named)
    return min(named, key=lambda row: facts[row.id].order) if named else None


def _kept_apart(work) -> bool:
    """A record someone rejected, or separated by hand, is never joined automatically."""
    fields = work.metadata_fields or {}
    return bool(fields.get("identity_rejected") or fields.get("display_separate"))


# --- existing records ---------------------------------------------------------------------


@dataclass(frozen=True)
class LeadFacts:
    copies: int
    data: int
    created_at: object
    id: UUID

    @property
    def order(self):
        """The maintainer's fixed order: a library copy, then more catalog data, then older."""
        return (not self.copies, -self.data, self.created_at, str(self.id))


async def provider_ids(db, roots) -> dict[UUID, dict[str, set[str]]]:
    """The accepted provider ids of each book's merged family."""
    from app.domain.work_graph import canonical_families

    found = {root: defaultdict(set) for root in roots}
    if roots:
        families = canonical_families(list(roots))
        for root, provider, external_id in await db.execute(
            select(families.c.work_id, WorkMetadataSource.provider, WorkMetadataSource.external_id)
            .join(families, families.c.origin_id == WorkMetadataSource.work_id)
            .where(WorkMetadataSource.accepted.is_(True))
        ):
            found[root][provider].add(str(external_id))
    return found


async def listed_ids(db, provider, roots) -> dict[UUID, set[str]]:
    """The provider's ids under which lists and follows show each book."""
    from app.domain.work_graph import canonical_families

    found = defaultdict(set)
    if roots:
        families = canonical_families(list(roots))
        for root, external_id in await db.execute(
            select(families.c.work_id, ListObservation.external_id)
            .join(families, families.c.origin_id == ListObservation.work_id)
            .join(ListSubscription, ListSubscription.id == ListObservation.subscription_id)
            .where(ListSubscription.provider == provider)
        ):
            found[root].add(str(external_id))
    return found


async def lead_facts(db, works) -> dict[UUID, LeadFacts]:
    from app.domain.work_graph import canonical_families

    roots = [work.id for work in works]
    copies, data = dict.fromkeys(roots, 0), dict.fromkeys(roots, 0)
    if roots:
        families = canonical_families(roots)
        for root, count in await db.execute(
            select(families.c.work_id, func.count(func.distinct(AssetContains.asset_id)))
            .join(AssetContains, AssetContains.work_id == families.c.origin_id)
            .where(AssetContains.verified.is_(True))
            .group_by(families.c.work_id)
        ):
            copies[root] = count
        for root, identifiers in await db.execute(
            select(families.c.work_id, Version.identifiers).join(
                Version, Version.work_id == families.c.origin_id
            )
        ):
            data[root] += len([value for value in (identifiers or {}).values() if value])
        for model in (WorkMetadataSource, SeriesMembership):
            for root, count in await db.execute(
                select(families.c.work_id, func.count())
                .select_from(families)
                .join(model, model.work_id == families.c.origin_id)
                .group_by(families.c.work_id)
            ):
                data[root] += count
    return {
        work.id: LeadFacts(copies[work.id], data[work.id], work.created_at, work.id)
        for work in works
    }


async def duplicate_groups(db) -> list[list]:
    """Books with more than one current record, the leading record first."""
    rows = (
        await db.execute(
            select(Work.id, Work.title, Work.authors, Work.language).where(
                Work.redirect_to.is_(None)
            )
        )
    ).all()
    by_title = defaultdict(list)
    for row in rows:
        if row.authors and (key := _main_key(row.title or "")):
            by_title[key].append(row.id)
    groups = []
    for ids in by_title.values():
        if len(ids) < 2:
            continue
        works = list(await db.scalars(select(Work).where(Work.id.in_(ids))))
        facts = await lead_facts(db, works)
        works.sort(key=lambda work: facts[work.id].order)
        numbers = await series_numbers(db, ids)
        while works:
            lead, rest = works[0], works[1:]
            same = [
                other
                for other in rest
                if same_record(
                    lead.title,
                    lead.authors,
                    lead.language,
                    other.title,
                    other.authors,
                    other.language,
                )
                and _titles_agree(lead, other)
                and not numbers_conflict(numbers[lead.id], numbers[other.id])
            ]
            if same:
                groups.append([lead, *same])
            works = [other for other in rest if other not in same]
    return groups


async def _in_use(db, work) -> str | None:
    if await db.scalar(
        select(AcquisitionReservation.id)
        .where(
            AcquisitionReservation.work_id.in_(family_ids(work.id)),
            AcquisitionReservation.state.in_(["selected", "committed"]),
        )
        .limit(1)
    ):
        return "a release is chosen or downloading"
    from app.domain.wanted_research import _searching

    if await db.scalar(
        select(AcquisitionIntent.id)
        .where(AcquisitionIntent.work_id.in_(family_ids(work.id)), _searching())
        .limit(1)
    ):
        return "a search is running"
    return None


# Words of a folder or file name that say nothing about which book it is.
_NAME_NOISE = {
    "a", "an", "and", "the", "by", "of", "retail", "epub", "ebook", "audiobook", "unabridged",
    "azw3", "mobi", "pdf", "m4b", "mp3",
}  # fmt: skip


def _copy_names(asset) -> list[str]:
    """What the library calls a copy: its title, its folder and, for an ebook, its files."""
    snapshot = asset.metadata_snapshot or {}
    names = [snapshot.get("title") or asset.title or ""]
    if folder := str(snapshot.get("path") or "").replace("\\", "/").rstrip("/"):
        names.append(re.sub(r"\.[a-z0-9]{2,4}$", "", folder.rsplit("/", 1)[-1], flags=re.I))
    if asset.medium == "ebook":
        for file in asset.files or []:
            name = str((file or {}).get("path") or "").replace("\\", "/").rsplit("/", 1)[-1]
            names.append(re.sub(r"\.[a-z0-9]{2,4}$", "", name, flags=re.I))
    return [name for name in names if name]


def copy_identity(work, copies) -> tuple[set[str], set[str]]:
    """(part numbers, other words) by which the library tells this record's copies apart
    from another book of the same title: "Gamer's Edition Part 1" of a yearbook."""
    known = _NAME_NOISE | set(bm.tokens(_main_key(work.title or "")))
    for text in work.authors or []:
        known |= set(bm.tokens(text))
    parts, words = set(), set()
    for asset in copies:
        snapshot = asset.metadata_snapshot or {}
        own = set(known)
        for text in [*(snapshot.get("authors") or []), *(snapshot.get("narrators") or [])]:
            own |= set(bm.tokens(str(text)))
        for entry in snapshot.get("series") or []:
            if isinstance(entry, dict):
                own |= set(bm.tokens(str(entry.get("name") or "")))
        for name in _copy_names(asset):
            parts |= {number for value in _PART.findall(name) if (number := _number(value))}
            words |= {w for w in bm.tokens(name) if w not in own and not w.isdigit()}
    return parts, words


async def _library_copies(db, clause) -> list:
    return list(
        await db.scalars(
            select(LibraryAsset)
            .where(
                LibraryAsset.id.in_(
                    select(AssetContains.asset_id).where(
                        AssetContains.verified.is_(True), clause(AssetContains.work_id)
                    )
                )
            )
            .order_by(LibraryAsset.id)
        )
    )


def copies_refusal(source, source_copies, lead, lead_copies) -> str | None:
    """T44.1: two library records are two books when their copies differ in subtitle
    or part number. Two copies of one medium are left apart too: the library shows them as
    two books, and a subtitle it does not pass on cannot be compared."""
    if not source_copies or not lead_copies:
        return None
    if {copy.id for copy in source_copies} & {copy.id for copy in lead_copies}:
        return None
    (parts, words), (lead_parts, lead_words) = (
        copy_identity(source, source_copies),
        copy_identity(lead, lead_copies),
    )
    if parts != lead_parts:
        return "both are in the library, with different part numbers"
    if words != lead_words:
        return "both are in the library, with different subtitles"
    if {copy.medium for copy in source_copies} & {copy.medium for copy in lead_copies}:
        return "the library has its own copy of each"
    return None


async def wrong_merges(db) -> list[tuple]:
    """Merges still in effect that this build's library rule would refuse:
    (merged record, record it was merged into, why). Read-only."""
    found = []
    for source in await db.scalars(
        select(Work).where(Work.redirect_to.is_not(None)).order_by(Work.title, Work.id)
    ):
        lead = await canonical_work(db, source.id)
        own = await _library_copies(db, lambda column, s=source: column == s.id)
        if not own:
            continue
        others = await _library_copies(
            db,
            lambda column, s=source, root=lead: and_(
                column.in_(family_ids(root.id)), column != s.id
            ),
        )
        if why := copies_refusal(source, own, lead, others):
            found.append((source, lead, why))
    return found


async def merge_refusal(db, source, lead) -> str | None:
    """Why ``source`` is not merged into ``lead`` automatically, or None when it may be."""
    from app.domain.visibility import visible_work

    for work in (source, lead):
        if _kept_apart(work):
            return "a record was rejected or separated by hand"
        fields = (work.metadata_fields or {}).get("fields", {})
        if any(fields.get(name, {}).get("locked") for name in ("title", "authors")):
            return "a title or author was entered by hand"
    if source.catalog_public and not lead.catalog_public:
        return "the leading record is private and the other is public"
    if not lead.catalog_public:
        if lead.catalog_owner_id and lead.catalog_owner_id != source.catalog_owner_id:
            return "the leading record is another user's private record"
        if not lead.catalog_owner_id and source.catalog_owner_id:
            owner = await db.get(User, source.catalog_owner_id)
            if owner is None or not await db.scalar(
                select(Work.id).where(Work.id == lead.id, visible_work(owner))
            ):
                return "the owner of the other record cannot see the leading record"
    ids = await provider_ids(db, [source.id, lead.id])
    for provider in ids[source.id].keys() & ids[lead.id].keys():
        if ids[source.id][provider] != ids[lead.id][provider]:
            return f"{provider} lists them as different books"
    copies = [
        await _library_copies(db, lambda column, w=work: column.in_(family_ids(w.id)))
        for work in (source, lead)
    ]
    if why := copies_refusal(source, copies[0], lead, copies[1]):
        return why
    return await _in_use(db, source) or await _in_use(db, lead)


async def merge_plan(db) -> list[dict]:
    """Every duplicate record and what the merge job does with it (read-only).

    A record joins the first one, in lead order, that it may join: two private records of
    one user still become one when the leading record of the book is someone else's.
    """
    plan = []
    for first, *others in await duplicate_groups(db):
        leads = [first]
        for source in others:
            refusals = []
            for lead in leads:
                why = await merge_refusal(db, source, lead)
                if why is None:
                    plan.append({"lead": lead, "source": source, "why": None})
                    break
                refusals.append(why)
            else:
                plan.append({"lead": first, "source": source, "why": refusals[0]})
                leads.append(source)
    return plan


async def merge_duplicates(limit: int = 25) -> list[UUID]:
    """Merge duplicate records with the ordinary merge: journaled, and undone from the
    corrections page. An undone merge is kept apart and never repeated."""
    from app.config import get_settings
    from app.db.session import session_factory
    from app.domain.work_merges import merge_works, preview_merge

    if get_settings().recovery_mode:
        return []
    async with session_factory()() as db:
        pairs = [
            (row["source"].id, row["lead"].id) for row in await merge_plan(db) if row["why"] is None
        ][:limit]
    merged = []
    for source_id, lead_id in pairs:
        # One transaction each: the merge holds the whole identity graph while it runs.
        async with session_factory()() as db, db.begin():
            admin = await db.scalar(
                select(User)
                .where(User.role == "admin", User.active.is_(True))
                .order_by(User.created_at, User.id)
                .limit(1)
            )
            if admin is None:
                return merged
            try:
                async with db.begin_nested():
                    preview = await preview_merge(db, source_id, lead_id, admin.id)
                    source, lead = await db.get(Work, source_id), await db.get(Work, lead_id)
                    if await merge_refusal(db, source, lead):
                        continue
                    await merge_works(db, admin.id, source_id, lead_id, preview["revision"])
            except HTTPException as error:
                log.info("Duplicate record %s was not merged: %s", source_id, error.detail)
                continue
        merged.append(source_id)
    return merged
