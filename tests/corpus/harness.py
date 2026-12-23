"""Run a corpus case through the build's real import decision, with no database.

Each case becomes a real EPUB in a temporary download folder. It is inspected with the
real inspector and grouped with the real grouping, then decided by
``fork/tools/decision_path.decide``: every gate from catalog match to edition lookup,
in plan_ready's order. Only database reads are answered from an in-memory catalog:

- ``match_group``'s candidate query returns the catalog editions that share an
  identifier or a title spelling with the file (the same discovery rule as its SQL);
- ``canonical_work``, the requester's saved series (``identity``), the lookup context
  and the current grouping come from the case;
- catalog-series corroboration (``corroborated_titles``) finds no fresh series catalog,
  so series labels are proved only by the series saved on the request.

A provider edition in the case answers the catalog lookup offline: the real
``matching_editions`` decides whether exactly one edition fits the file.
"""

from __future__ import annotations

import importlib.util
import itertools
import sys
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid5
from xml.sax.saxutils import escape

from app.adapters.catalog_types import BookData, EditionData
from app.db.models import DownloadInspection, Version, Work
from app.domain.catalog_titles import display_title
from app.domain.title_matching import title_search_variants
from app.importing import catalog_resolution, linked_download, matching, series_identity
from app.importing.grouping import proposed
from app.importing.inspection import inspect_download
from app.importing.match_evidence import catalog_identifiers, group_evidence

_TOOLS = Path(__file__).resolve().parents[2] / "fork" / "tools" / "decision_path.py"
_spec = importlib.util.spec_from_file_location("decision_path", _TOOLS)
decision_path = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("decision_path", decision_path)
_spec.loader.exec_module(decision_path)

NS = uuid5(UUID(int=0), "dewarr-corpus")


@dataclass
class Case:
    """One download linked to one ebook request. Absent fields mean "not in the file"."""

    id: str
    title: str  # requested (catalog) title
    authors: tuple[str, ...]
    expect: str  # "import" or "hold:<hold code>" (see app.importing.hold_reasons)
    file_title: str | None = None  # embedded dc:title; None = untagged
    file_authors: tuple[str, ...] = ()
    ids: tuple[tuple[str | None, str], ...] = ()  # (opf:scheme, value)
    file: str | None = None  # file name; default "<title> - <author>.epub"
    folder: str | None = None  # release folder; None = a single-file download
    release: str | None = None  # indexer release name; default = file stem
    series: tuple[tuple[str, str | None], ...] = ()  # series saved on the request
    catalog: tuple[
        dict, ...
    ] = ()  # catalog ebook editions: {"ids": {...}, "title": ..., "work": "other",
    #          "pending": True (a provider refresh left a metadata review pending)}
    provider: dict | None = None  # catalog lookup answer: {"title", "authors", "ids": {...}}
    packaging: str = "plain"  # see PACKAGING
    language: str = "en"
    note: str = ""
    not_wanted: str | None = None  # why the request no longer wants the book (replay gate)
    # Item 4: more EPUBs in the same release folder, one file group each:
    # {"file": name, "title": embedded title, "authors": (...), "ids": ((scheme, value),)}
    others: tuple[dict, ...] = ()
    checks: dict = field(default_factory=dict)  # separate-function expectations

    def __post_init__(self):
        if self.file is None:
            self.file = f"{self.title} - {self.authors[0]}.epub"
        if self.release is None:
            self.release = Path(self.file).stem if self.folder is None else self.folder


# EPUB packaging variants: extra entries and the encryption.xml body, if any.
_FONT_ITEM = '<item id="font" href="font.otf" media-type="application/vnd.ms-opentype"/>'


def _encryption(algorithm, uri="OEBPS/font.otf", extra=""):
    return (
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
        'xmlns:enc="http://www.w3.org/2001/04/xmlenc#" '
        'xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
        f'<enc:EncryptedData><enc:EncryptionMethod Algorithm="{algorithm}"/>{extra}'
        f'<enc:CipherData><enc:CipherReference URI="{uri}"/></enc:CipherData>'
        "</enc:EncryptedData></encryption>"
    )


IDPF = "http://www.idpf.org/2008/embedding"
ADOBE = "http://ns.adobe.com/pdf/enc#RC"
AES = "http://www.w3.org/2001/04/xmlenc#aes128-cbc"
PACKAGING = {
    "plain": {},
    "idpf-font": {"font": True, "encryption": _encryption(IDPF)},
    "adobe-font": {"font": True, "encryption": _encryption(ADOBE)},
    "idpf-font-2": {
        "font": True,
        "encryption": _encryption(IDPF).replace(
            "</encryption>",
            f'<enc:EncryptedData><enc:EncryptionMethod Algorithm="{ADOBE}"/>'
            '<enc:CipherData><enc:CipherReference URI="OEBPS/font.otf"/></enc:CipherData>'
            "</enc:EncryptedData></encryption>",
        ),
    },
    "adept": {"rights": True, "encryption": _encryption(AES, "OEBPS/chapter.xhtml")},
    "aes-content": {"encryption": _encryption(AES, "OEBPS/chapter.xhtml")},
    "aes-font-keyinfo": {
        "font": True,
        "encryption": _encryption(AES, extra="<ds:KeyInfo><ds:KeyName>k</ds:KeyName></ds:KeyInfo>"),
    },
    "obfuscated-chapter": {"encryption": _encryption(IDPF, "OEBPS/chapter.xhtml")},
    "rights-only": {"rights": True},
    "empty-encryption": {
        "encryption": '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"/>'
    },
    "missing-font": {"font": "declared-only", "encryption": _encryption(IDPF)},
    "no-spine-content": {"chapter": False},
}


def build_epub(path: Path, case: Case):
    variant = PACKAGING[case.packaging]
    meta = ["<dc:language>" + escape(case.language) + "</dc:language>"]
    if case.file_title is not None:
        meta.append(f"<dc:title>{escape(case.file_title)}</dc:title>")
    meta += [f"<dc:creator>{escape(name)}</dc:creator>" for name in case.file_authors]
    for scheme, value in case.ids:
        attribute = f' opf:scheme="{escape(scheme)}"' if scheme else ""
        meta.append(f"<dc:identifier{attribute}>{escape(value)}</dc:identifier>")
    meta.append(
        '<dc:identifier id="uid">urn:uuid:00000000-0000-4000-8000-000000000000</dc:identifier>'
    )
    font = variant.get("font")
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:opf="http://www.idpf.org/2007/opf">' + "".join(meta) + "</metadata>"
        '<manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
        + (_FONT_ITEM if font else "")
        + '</manifest><spine><itemref idref="chapter"/></spine></package>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("mimetype", "application/epub+zip")
        book.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
        )
        book.writestr("OEBPS/book.opf", opf)
        if variant.get("chapter", True):
            book.writestr(
                "OEBPS/chapter.xhtml",
                '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Invented corpus text.</p>'
                "</body></html>",
            )
        if font is True:
            book.writestr("OEBPS/font.otf", b"invented font bytes")
        if "encryption" in variant:
            book.writestr("META-INF/encryption.xml", variant["encryption"])
        if variant.get("rights"):
            book.writestr("META-INF/rights.xml", "<rights/>")


def _version(work_id, ids, title, version_id, medium="ebook"):
    return Version(
        id=version_id,
        work_id=work_id,
        medium=medium,
        title=title,
        language="en",
        narrators=[],
        abridged=None,
        publication_year=None,
        identifiers=dict(ids),
    )


class FakeDB:
    """The catalog and records one case needs; any other database use fails loudly."""

    def __init__(self, works, versions, inspection, pending=frozenset()):
        self.works, self.versions, self.inspection = works, versions, inspection
        self.pending = pending
        self.facts = None
        self.medium = None

    async def execute(self, statement, *args, **kwargs):
        # match_group's candidate query: shared identifier, or a title spelling.
        wanted = {(item.namespace, item.value) for item in self.facts.identifiers}
        spellings = {
            variant for title in self.facts.titles for variant in title_search_variants(title)
        }
        rows = []
        for version in self.versions.values():
            work = self.works[version.work_id]
            shared = bool(wanted & catalog_identifiers(version.identifiers))
            titled = display_title(work.title) in spellings or (
                version.title and display_title(version.title) in spellings
            )
            if version.medium == self.medium and (shared or titled):
                rows.append((version, work, version.id in self.pending, shared))
        rows.sort(key=lambda row: (not row[3], str(row[0].id)))
        return SimpleNamespace(all=lambda: rows)

    async def get(self, model, identifier, **kwargs):
        if model is Version:
            return self.versions.get(identifier)
        if model is Work:
            return self.works.get(identifier)
        if model is DownloadInspection:
            return self.inspection
        raise AssertionError(f"unexpected database read: {model.__name__}")

    async def scalar(self, *args, **kwargs):
        raise AssertionError("unexpected database query (scalar)")

    async def scalars(self, statement, *args, **kwargs):
        # linked_download.edition_identified: the identifiers of one work's editions.
        columns = [column.get("name") for column in statement.column_descriptions]
        if columns == ["identifiers"] and statement.column_descriptions[0]["entity"] is Version:
            work_id = statement.whereclause.right.value
            return [v.identifiers for v in self.versions.values() if v.work_id == work_id]
        raise AssertionError("unexpected database query (scalars)")


async def decide(case: Case, root: Path):
    """The full linked-download decision for one case (a decision_path.Decision)."""
    counter = itertools.count(1)
    work = Work(
        id=uuid5(NS, case.id + ":work"),
        title=case.title,
        authors=list(case.authors),
        language="en",
        metadata_fields={},
        redirect_to=None,
    )
    other = Work(
        id=uuid5(NS, case.id + ":other"),
        title="An Unrelated Book",
        authors=["Someone Else"],
        language="en",
        metadata_fields={},
        redirect_to=None,
    )
    works = {work.id: work, other.id: other}
    versions, pending = {}, set()
    for entry in case.catalog:
        target = other if entry.get("work") == "other" else work
        version_id = uuid5(NS, f"{case.id}:catalog:{next(counter)}")
        versions[version_id] = _version(
            target.id, entry.get("ids", {}), entry.get("title"), version_id
        )
        if entry.get("pending"):
            pending.add(version_id)

    # The download, inspected and grouped by the build's own code.
    relative = case.folder or case.file
    build_epub(root / (f"{case.folder}/{case.file}" if case.folder else case.file), case)
    for other in case.others:
        build_epub(
            root / case.folder / other["file"],
            replace(
                case,
                file=other["file"],
                file_title=other.get("title"),
                file_authors=tuple(other.get("authors", ())),
                ids=tuple(other.get("ids", ())),
                others=(),
            ),
        )
    snapshot = inspect_download(root, relative)
    grouping = proposed(snapshot)
    inspection = DownloadInspection(id=uuid5(NS, case.id + ":inspection"), state="ready")
    inspection.snapshot = snapshot
    db = FakeDB(works, versions, inspection, frozenset(pending))
    if grouping.groups:
        db.facts = group_evidence(snapshot, grouping.groups[0])
        db.medium = grouping.groups[0].medium

    release = {
        "source": "prowlarr",
        "title": case.release,
        "raw_title": case.release,
        "authors": [],
        "medium": "ebook",
        "tags": [],
        "coverage": [],
    }
    requirements = {
        "medium": "ebook",
        "language": "en",
        "abridged": None,
        "version_id": None,
        "required_narrators": [],
    }
    selection = SimpleNamespace(
        id=uuid5(NS, case.id + ":selection"),
        owner_id=uuid5(NS, "owner"),
        frozen={
            "origin_work_id": str(work.id),
            "requirements": requirements,
            "release": release,
            "descriptor": {"name": case.folder or case.file, "files": []},
            "slot": "ebook",
        },
    )
    row = SimpleNamespace(id=uuid5(NS, case.id + ":row"), evidence={}, inspection_id=inspection.id)
    series = [{"name": name, "position": position} for name, position in case.series]
    inputs = {
        "title": case.title,
        "authors": list(case.authors),
        "sources": [],
        "settings": {"primary": "openlibrary"},
        "requester_id": str(selection.owner_id),
        "account_generation": 0,
        "group_key": grouping.groups[0].key if grouping.groups else "",
        "requirements": requirements,
    }

    real_match_group = matching.match_group

    async def match_group(_db, snapshot, revision, group, **kwargs):
        # The candidate query answers for the group being matched (several groups).
        db.facts, db.medium = group_evidence(snapshot, group), group.medium
        return await real_match_group(_db, snapshot, revision, group, **kwargs)

    async def canonical_work(_db, identifier):
        return works[UUID(str(identifier))]

    async def identity(_db, _work, _owner):
        return {"series": series}

    async def corroborated_titles(*args, **kwargs):
        return ()

    async def inspection_match(_db, _inspection, group):
        return await linked_download.file_match(_db, work, selection, inspection, group)

    async def context(_db, _row, _group_key, **kwargs):
        return inputs, SimpleNamespace(id=selection.owner_id), work, None

    async def current_grouping(_db, _inspection):
        return "grouping", grouping

    def resolve_lookup(facts):
        """The provider answers with its book; the real matching_editions decides."""
        if not case.provider:
            return None
        book = BookData(
            provider="openlibrary",
            external_id="openlibrary:corpus",
            title=case.provider.get("title", case.title),
            authors=list(case.provider.get("authors", case.authors)),
            editions=[
                EditionData(
                    external_id="openlibrary:corpus-edition",
                    title=case.provider.get("title", case.title),
                    medium="ebook",
                    language="en",
                    identifiers=case.provider["ids"],
                )
            ],
        )
        found = catalog_resolution.matching_editions(book, facts, "ebook")
        if len(found) != 1:
            return None
        version_id = uuid5(NS, case.id + ":resolved")
        version = _version(work.id, found[0].identifiers, found[0].title, version_id)
        versions[version_id] = version
        return version

    with ExitStack() as stack:
        for target, name, value in (
            (matching, "canonical_work", canonical_work),
            (linked_download, "canonical_work", canonical_work),
            (linked_download, "identity", identity),
            (linked_download, "inspection_match", inspection_match),
            (series_identity, "corroborated_titles", corroborated_titles),
            (catalog_resolution, "context", context),
            (catalog_resolution, "current_grouping", current_grouping),
            (decision_path, "match_group", match_group),
        ):
            stack.enter_context(mock.patch.object(target, name, value))
        return await decision_path.decide(
            db,
            row=row,
            selection=selection,
            inspection=inspection,
            grouping_revision="grouping",
            grouping=grouping,
            work=work,
            approver=SimpleNamespace(id=selection.owner_id),
            new_id=lambda: uuid5(NS, f"{case.id}:new:{next(counter)}"),
            resolve_lookup=resolve_lookup,
            not_wanted=case.not_wanted,
        )
