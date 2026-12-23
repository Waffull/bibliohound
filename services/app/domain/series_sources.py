"""T39: series facts from existing metadata sources, not derived from
release names. The same approach Audiobookshelf and Grimmory use: ask the book sources
that store series and positions, and read the book's own file tags at import.

Order: Hardcover first (already connected; stores series and positions),
then the Audible catalog (BiblioHound's existing adapter), then Wikidata when both miss, cannot be
reached, or hit their limits. Results are cached; calls are paced and back off on limits
(``CatalogGateway`` in the app, ``DirectRequests`` in the read-only replay). If every source
fails, nothing blocks: the matcher accepts an unknown position with a logged note.

The facts for one book are kept in ``provider_cache`` under ``series-facts:<work id>`` (no
schema change) and merged into the matcher's catalog facts (``book_identity``).
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.adapters.contracts import AdapterError, FailureKind
from app.domain import book_match as bm

logger = logging.getLogger(__name__)
SOURCES = ("hardcover", "audible", "wikidata")
KEEP_FOUND = timedelta(days=30)
KEEP_NONE = timedelta(days=7)
KEEP_FAILED = timedelta(hours=6)
WIKIDATA_INTERVAL = 2.0  # seconds between Wikidata queries (their policy asks for restraint)


def cache_key(work_id) -> str:
    return f"series-facts:{str(work_id).replace('-', '')}"[:64]


# --- the requested book, as the catalog knows it ---------------------------------------------


@dataclass
class Query:
    """T40: what identifies the catalog book at a source. A source's
    record counts only when it is this book: its linked id, an ISBN or ASIN, or its full
    title (with the subtitle the catalog or a source has) and its authors."""

    title: str
    authors: list[str]
    full_titles: list[str] = field(default_factory=list)  # longer forms of the title
    isbns: list[str] = field(default_factory=list)
    asins: list[str] = field(default_factory=list)
    hardcover_ids: list[str] = field(default_factory=list)
    language: str = "en"

    @property
    def titles(self) -> list[str]:
        out = [self.title]
        for t in self.full_titles:
            t = without_label(t)
            if _words(t) not in [_words(o) for o in out]:
                out.append(t)
        return out

    @property
    def longest(self) -> str:
        return max(self.titles, key=lambda t: len(_words(t)))

    @property
    def has_subtitle(self) -> bool:
        return any(_words(_main_title(t)) != _words(t) for t in self.titles)


def as_query(value) -> Query:
    return value if isinstance(value, Query) else Query(str(value), [])


# --- matching a source's record to the requested book -------------------------------------


def _words(value: str) -> list[str]:
    words = bm.tokens(value or "")
    return words[1:] if words and words[0] in bm.ARTICLES else words


_LABEL = re.compile(
    r"(?i)(?:\b(?:book|bk|band|volume|vol|part|tome|episode|no|number)\.?\s*(?:\d+|[ivxlc]+|one|two|"
    r"three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b|#\s*\d+|\b(?:a|an)?\s*(?:\w+\s+){0,4}"
    r"(?:novel|novella|roman|thriller|mystery|memoir)\s*$|\b(?:edition|anniversary|unabridged|"
    r"abridged|illustrated|annotated|deluxe|reissue)\b)"
)


def without_label(value: str) -> str:
    """T40 (live measure): a subtitle that only labels the book ("Chronicles of the Black
    Company, Book 1", "A Hunger Games Novel", "Band 1 - Roman") is not part of the title
    that identifies the work: the main title alone is compared."""
    main = _main_title(value)
    rest = (value or "")[len(main) :].strip(" :-\u2013([])")
    return main if rest and _LABEL.search(rest) else value


def _main_title(value: str) -> str:
    return re.split(r"\s*[:(\[]|\s[-–]\s", value or "", maxsplit=1)[0]


def same_title(found: str, query: Query) -> bool:
    """The source's title is one of the catalog's titles word for word (subtitle included)."""
    forms = [w for w in (_words(found), _words(without_label(found))) if w]
    titles = query.titles
    if query.has_subtitle:  # T40 (item 1a): then only the full title (with it) counts
        titles = [t for t in titles if _words(_main_title(t)) != _words(t)]
    return any(w == _words(t) for w in forms for t in titles)


def short_title(found: str, query: Query) -> bool:
    """The source's main title (before a subtitle) is the catalog's short title."""
    return bool(_words(found)) and _words(_main_title(found)) == _words(query.title)


def title_fits(found: str, title: str) -> bool:
    """Word for word, or one is the other's main title (used only to match a source's
    series list to catalog books, never to identify the requested book)."""
    a, b = _words(found), _words(title)
    if not a or not b:
        return False
    return a == b or _words(_main_title(found)) == b or _words(_main_title(title)) == a


def bare(found: str) -> bool:
    """The source's title has no subtitle of its own (a label one does not count)."""
    return _words(without_label(found)) == _words(_main_title(found))


def pick(records, query: Query, title_of, authors_of):
    """(record or None, why). Exact full title and authors first. Else the short title,
    only when exactly one work by these authors carries it and that record has no other
    subtitle of its own ("Krondor: The Betrayal" is never "Krondor: Tear of the Gods").
    Several works sharing the short title: ambiguous, nothing stored."""
    by_author = [r for r in records if authors_fit(authors_of(r), query.authors)]
    exact = [r for r in by_author if same_title(title_of(r), query)]
    if exact:
        return exact[0], "full title and author"
    short = [r for r in by_author if short_title(title_of(r), query)]
    works = {tuple(_words(without_label(title_of(r)))) for r in short}
    if len(works) > 1:
        names = ", ".join(sorted({title_of(r) for r in short})[:4])
        return (
            None,
            f"ambiguous: {len(works)} works match the short title ({names}); stored nothing",
        )
    plain = [r for r in short if not query.has_subtitle or bare(title_of(r))]
    if plain:
        return plain[0], "short title, one work by these authors"
    return None, None


def collection_key(title: str) -> str:
    """'The Darkwar Saga' -> 'darkwar' (collection_books.series_key)."""
    from app.domain.collection_books import series_key

    return series_key(title)


def _surnames(names) -> set[str]:
    out = set()
    for name in names or []:
        words = [w for w in bm.tokens(name) if len(w) > 1 and w not in {"jr", "sr", "ii", "iii"}]
        if words:
            out.add(words[-1])
    return out


def authors_fit(found, authors) -> bool:
    return not authors or bool(_surnames(found) & _surnames(authors))


def _position(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    m = re.fullmatch(r"(\d{1,4})(?:\.0+)?|(\d{1,4}\.\d{1,2})", text)
    if not m:
        return None
    return m.group(1) or m.group(2).rstrip("0").rstrip(".")


def _result(source, status, detail="", **values) -> dict:
    return {"source": source, "status": status, "detail": (detail or "")[:300], **values}


def _table(rows) -> dict:
    """position -> title from (position, title, weight) rows of one series: collections and
    duplicate entries are left out; the best-known title wins a shared position."""
    best = {}
    for pos, title, weight in rows:
        if not pos or not title or bm.collection_wording(title):
            continue
        if pos not in best or weight > best[pos][1]:
            best[pos] = (title, weight)
    return {p: t for p, (t, _) in best.items()}


# --- the three sources -----------------------------------------------------------------------

HC_EDITIONS = """query EditionBooks($isbns: [String!]!, $asins: [String!]!) {
 editions(where: {_or: [{isbn_13: {_in: $isbns}}, {isbn_10: {_in: $isbns}},
   {asin: {_in: $asins}}]}, limit: 20) { book_id }
}"""
HC_SERIES_WORKS = """query SeriesWorks($id: Int!, $lang: String!) {
 series(where: {id: {_eq: $id}}, limit: 1) { id name
  book_series(where: {compilation: {_eq: false}}, order_by: {position: asc}, limit: 400) {
   position details
   book { id title users_count canonical_id
    editions(where: {language: {code2: {_eq: $lang}}}, limit: 1) { id } } } }
}"""


async def hardcover_series_table(provider, series_id: str, language: str = "en") -> dict:
    """T40 (test.39 item 1c): the series' own list of works: one entry per position,
    without duplicates or translations (``canonical_id`` set), editions in another language
    only, collections, or entries covering several positions ("1-4")."""
    data = await provider.query(HC_SERIES_WORKS, {"id": int(series_id), "lang": language})
    rows = []
    for series in data.get("series") or []:
        for row in series.get("book_series") or []:
            book = row.get("book") or {}
            pos = _position(row.get("position"))
            if not pos or _position(row.get("details") or pos) != pos:
                continue  # "1-4", "1, 2": several positions
            if book.get("canonical_id") or not book.get("editions"):
                continue  # a duplicate or a translation of another record
            rows.append((pos, book.get("title"), book.get("users_count") or 0))
    return _table(rows)


async def hardcover(request, query, authors=None) -> dict:
    from app.adapters.catalog_providers import Hardcover

    query = as_query(query) if authors is None else Query(str(query), list(authors))
    provider = Hardcover(request)
    ids, how = list(query.hardcover_ids), "linked Hardcover record"
    if not ids and (query.isbns or query.asins):
        data = await provider.query(HC_EDITIONS, {"isbns": query.isbns, "asins": query.asins})
        ids = sorted({str(e["book_id"]) for e in data.get("editions") or [] if e.get("book_id")})
        how = "ISBN or ASIN"
        if len(ids) > 1:
            why = f"the ISBN/ASIN belongs to {len(ids)} Hardcover books; stored nothing"
            return _result("hardcover", "ambiguous", why)
    if not ids:
        text = " ".join([query.longest, *sorted(_surnames(query.authors))[:1]])
        hits = (await provider.search(text, 1)).items
        hit, how = pick(hits, query, lambda h: h.title, lambda h: h.authors)
        if hit is None:
            why = how or f"no Hardcover book titled {query.longest!r} by these authors"
            return _result("hardcover", "ambiguous" if how else "none", why)
        ids = [hit.external_id]
    book = (await provider.fetch_many(ids[:1])).get(ids[0])
    if book is None:
        return _result("hardcover", "none", "the Hardcover record is gone")
    if not authors_fit(book.authors, query.authors):
        return _result("hardcover", "none", f"Hardcover's {book.title!r} has other authors")
    series, members, contents = [], {}, {}
    for s in book.series:
        if not s.compilation and _position(s.position):
            series.append([s.name, _position(s.position)])
        if s.external_id and len(members) + len(contents) < 3:
            try:
                table = await hardcover_series_table(provider, s.external_id, query.language)
            except AdapterError as error:
                logger.info("Hardcover series %s not read: %s", s.external_id, error)
                continue
            (contents if s.compilation else members)[s.name] = table
    if not series and not contents:
        return _result("hardcover", "none", f"Hardcover's {book.title!r} is in no series",
                       title=book.title, matched=how)  # fmt: skip
    return _result("hardcover", "found", "", series=series, title=book.title, members=members,
                   contents=contents, matched=how, record=book.external_id)  # fmt: skip


async def audible(request, query, authors=None) -> dict:
    from app.adapters.audible import GROUPS

    query = as_query(query) if authors is None else Query(str(query), list(authors))
    if query.asins:
        value = await request("GET", f"1.0/catalog/products/{query.asins[0]}",
                              params={"response_groups": GROUPS})  # fmt: skip
        rows = [value.get("product")] if isinstance(value, dict) and value.get("product") else []
        how = "ASIN"
    else:
        keywords = " ".join([query.longest, *sorted(_surnames(query.authors))[:1]])
        value = await request(
            "GET", "1.0/catalog/products",
            params={"keywords": keywords, "num_results": 20, "page": 0, "response_groups": GROUPS},
        )  # fmt: skip
        rows = value.get("products") if isinstance(value, dict) else None
        how = None
    if not isinstance(rows, list):
        raise AdapterError(FailureKind.PARSER, "The Audible search response is incomplete")
    rows = [r for r in rows if isinstance(r, dict) and r.get("title")]

    def full(row):
        sub = str(row.get("subtitle") or "")
        if sub and not re.search(r"\b(book|volume|vol|part)\b|\d", sub, re.I):
            return f"{row['title']}: {sub}"
        return str(row["title"])

    def credits(row):
        return [a.get("name") for a in row.get("authors") or [] if isinstance(a, dict)]

    english = [r for r in rows if str(r.get("language") or "english").lower() in {"english", "en"}]
    if how:
        hit = english[0] if english else None
    else:
        hit, how = pick(english, query, full, credits)
    if hit is None:
        return _result("audible", "ambiguous" if how else "none",
                       how or "no Audible recording of this book by these authors")  # fmt: skip
    series = [
        [s["title"], _position(s.get("sequence"))]
        for s in hit.get("series") or []
        if isinstance(s, dict) and s.get("title") and _position(s.get("sequence"))
    ]
    members = {}
    for name, _ in series:
        rows_of = []
        for r in english:
            if not authors_fit(credits(r), query.authors):
                continue
            for s in r.get("series") or []:
                if isinstance(s, dict) and bm.tokens(s.get("title") or "") == bm.tokens(name):
                    rows_of.append((_position(s.get("sequence")), str(r["title"]), 1))
        members[name] = _table(rows_of)
    if not series:
        return _result("audible", "none", "Audible's recording names no series", title=full(hit),
                       matched=how)  # fmt: skip
    return _result("audible", "found", "", series=series, title=full(hit), members=members,
                   contents={}, matched=how, record=hit.get("asin"))  # fmt: skip


def _sparql_text(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid SPARQL string literal


async def wikidata(request, query, authors=None) -> dict:
    """Wikidata's own search (EntitySearch, fast) for the title, then the exact label and an
    author whose name holds a catalog surname; series (P179) with ordinal (P1545)."""
    query = as_query(query) if authors is None else Query(str(query), list(authors))
    surname = sorted(_surnames(query.authors))[0] if query.authors else ""
    sparql = f"""SELECT ?item ?label ?seriesLabel ?ordinal WHERE {{
  SERVICE wikibase:mwapi {{ bd:serviceParam wikibase:endpoint "www.wikidata.org";
    wikibase:api "EntitySearch"; mwapi:search {_sparql_text(query.longest)}; mwapi:language "en".
    ?item wikibase:apiOutputItem mwapi:item. }}
  ?item rdfs:label ?label . FILTER(LANG(?label) = "en")
  ?item wdt:P50 ?author . ?author rdfs:label ?al .
  FILTER(LANG(?al) = "en" && CONTAINS(LCASE(?al), {_sparql_text(surname)}))
  ?item p:P179 ?st . ?st ps:P179 ?series . OPTIONAL {{ ?st pq:P1545 ?ordinal }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}} LIMIT 30"""
    value = await request("GET", "sparql", params={"query": sparql, "format": "json"})
    rows = ((value or {}).get("results") or {}).get("bindings")
    if not isinstance(rows, list):
        raise AdapterError(FailureKind.PARSER, "The Wikidata response is incomplete")
    items = {}
    for row in rows:
        items.setdefault(row["item"]["value"], {"label": row["label"]["value"], "rows": []})[
            "rows"].append(row)  # fmt: skip
    hit, how = pick(list(items.values()), query, lambda i: i["label"], lambda i: query.authors)
    if hit is None:
        return _result("wikidata", "ambiguous" if how else "none",
                       how or "Wikidata has no series for this title and author")  # fmt: skip
    series = []
    for row in hit["rows"]:
        name = (row.get("seriesLabel") or {}).get("value")
        pos = _position((row.get("ordinal") or {}).get("value"))
        if name and pos and not re.fullmatch(r"Q\d+", name):
            if not any(bm.tokens(n) == bm.tokens(name) for n, _ in series):
                series.append([name, pos])
    if not series:
        return _result("wikidata", "none", "Wikidata names no series position for this book")
    return _result("wikidata", "found", "", series=series, title=None, members={}, contents={},
                   matched=how)  # fmt: skip


ASK = {"hardcover": hardcover, "audible": audible, "wikidata": wikidata}
RECORD_VERSION = 2  # T40: records from the test.39 lookup (short-title matches) are ignored


async def lookup(query, authors=None, requests=None) -> dict:
    """Ask the sources in order; ``requests`` maps a source to its request callable (a
    missing source is reported as skipped). Stops at the first source that identifies the
    book and gives a position. A source that cannot identify the book adds nothing. Never
    raises."""
    if requests is None:  # lookup(query, requests)
        query, requests = as_query(query), authors
    elif not isinstance(query, Query):
        query = Query(str(query), list(authors or []))
    tried = []
    facts = {"series": [], "title": None, "members": {}, "contents": {}}
    for source in SOURCES:
        request = requests.get(source)
        if request is None:
            tried.append(
                _result(source, "skipped", requests.get(f"{source}:why") or "not configured")
            )
            continue
        try:
            async with asyncio.timeout(90):
                result = await ASK[source](request, query)
        except AdapterError as error:
            status = "limited" if error.kind == FailureKind.RATE_LIMIT else "failed"
            result = _result(source, status, str(error) or error.kind.value)
        except Exception as error:  # noqa: BLE001 - a source failing never blocks
            result = _result(source, "failed", f"{type(error).__name__}: {error}")
        tried.append(result)
        if result["status"] != "found":
            continue
        for name, pos in result.get("series") or []:
            if not any(bm.tokens(r[0]) == bm.tokens(name) for r in facts["series"]):
                facts["series"].append([name, pos])
        if result.get("title") and not facts["title"]:
            facts["title"] = result["title"]
        for key in ("members", "contents"):
            for name, table in (result.get(key) or {}).items():
                facts[key].setdefault(name, {}).update(
                    {p: t for p, t in table.items() if p not in facts[key].get(name, {})}
                )
        if facts["series"]:
            break
    found = next((t["source"] for t in tried if t["status"] == "found"), None)
    return {**facts, "sources": tried, "found_by": found, "version": RECORD_VERSION,
            "query": {"title": query.title, "full_titles": query.full_titles},
            "checked_at": datetime.now(UTC).isoformat()}  # fmt: skip


def position_source(record: dict | None) -> str:
    """Which source gave the book's series position, for the replay's coverage report."""
    if not record:
        return "not looked up yet"
    for t in record.get("sources") or []:
        if t["status"] == "found" and t.get("series"):
            names = ", ".join(f"{n} #{p}" for n, p in t["series"])
            return f"{t['source']} ({names}; matched by {t.get('matched') or '?'})"
    if record.get("contents"):
        return f"{record.get('found_by')}: a collection of {', '.join(record['contents'])}"
    states = ", ".join(f"{t['source']} {t['status']}" for t in record.get("sources") or [])
    return f"nothing found ({states})"


# --- request callables -----------------------------------------------------------------------


class DirectRequests:
    """The replay's requests: read-only (no database writes), paced per host, cached in
    memory, and a source that answers with a limit is not asked again in this run."""

    def __init__(self, *, hardcover_token: str | None = None, timeout: float = 20.0):
        import httpx

        from app.adapters.audible import MARKETPLACES
        from app.adapters.http import user_agent
        from app.config import get_settings

        settings = get_settings()
        self.client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": user_agent(), "Accept": "application/json"},
        )  # fmt: skip
        self.bases = {
            "hardcover": settings.hardcover_url.rstrip("/"),
            "audible": f"https://api.audible.{MARKETPLACES[settings.audible_region]}",
            "wikidata": "https://query.wikidata.org",
        }
        from app.adapters.http import bare_token

        self.token = bare_token(hardcover_token)
        self.cache, self.next_at, self.limited, self.timeouts = {}, {}, {}, {}
        self.intervals = {"hardcover": 1.1, "audible": 1.1, "wikidata": WIKIDATA_INTERVAL}

    async def close(self):
        await self.client.aclose()

    def requests(self) -> dict:
        out = {source: self._for(source) for source in SOURCES}
        if not self.token:
            out.pop("hardcover")
            # T43: no token entered -> Hardcover is never called.
            out["hardcover:why"] = "skipped (no token)"
        return out

    def _for(self, source):
        async def request(method, path, *, params=None, json=None):
            import httpx

            if source in self.limited:
                raise AdapterError(FailureKind.RATE_LIMIT, self.limited[source])
            key = hashlib.sha256(repr((source, method, path, params, json)).encode()).hexdigest()
            if key in self.cache:
                return self.cache[key]
            wait = self.next_at.get(source, 0) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self.next_at[source] = time.monotonic() + self.intervals[source]
            headers = {"Authorization": f"Bearer {self.token}"} if source == "hardcover" else {}
            try:
                response = await self.client.request(
                    method, f"{self.bases[source]}/{path}", params=params, json=json,
                    headers=headers,
                )  # fmt: skip
            except httpx.TimeoutException as error:
                # T40: a source that keeps timing out (Wikidata's query
                # service under load) is not asked again this run after two timeouts.
                self.timeouts[source] = self.timeouts.get(source, 0) + 1
                if self.timeouts[source] >= 2:
                    self.limited[source] = f"{source} timed out twice; not asked again this run"
                raise AdapterError(FailureKind.TIMEOUT, f"{type(error).__name__}") from error
            except httpx.HTTPError as error:
                raise AdapterError(FailureKind.UNAVAILABLE, f"{type(error).__name__}") from error
            if response.status_code == 429:
                wait = response.headers.get("retry-after", "")
                if wait.isdigit() and int(wait) <= 60 and not getattr(request, "retried", 0):
                    request.retried = 1  # honour one short Retry-After, then go on
                    await asyncio.sleep(int(wait))
                    try:
                        return await request(method, path, params=params, json=json)
                    finally:
                        request.retried = 0
                self.limited[source] = f"{source} answered 429 (limit); not asked again this run"
                raise AdapterError(FailureKind.RATE_LIMIT, self.limited[source])
            if response.status_code == 403 and source == "wikidata":
                # T41: asked once per run, then left out, with what
                # Wikimedia said; the contact setting stays optional.
                said = " ".join(re.sub(r"<[^>]+>", " ", response.text or "").split())[:160]
                agent = self.client.headers.get("User-Agent", "")
                self.limited[source] = (
                    f"Wikidata refused the request (HTTP 403) for User-Agent {agent!r}"
                    + (f"; it said: {said}" if said else "")
                    + "; Wikidata is left out of this run (BOOK_METADATA_CONTACT can replace "
                    "the project URL in the User-Agent with an email)"
                )
                raise AdapterError(FailureKind.PERMISSION, self.limited[source])
            if response.status_code in {401, 403} and source == "hardcover":
                # T43: the entered token was refused; asked once.
                self.limited[source] = (
                    f"token refused (HTTP {response.status_code}); replace the Hardcover token"
                )
                raise AdapterError(FailureKind.AUTHENTICATION, self.limited[source])
            if response.status_code >= 400:
                raise AdapterError(FailureKind.UNAVAILABLE, f"HTTP {response.status_code}")
            value = response.json()
            self.cache[key] = value
            return value

        return request


async def gateway_lookup(query, hardcover: tuple | None) -> dict:
    """The running BiblioHound's lookup: each source through ``CatalogGateway`` (persisted HTTP
    cache, shared budget and pacing, back-off on limits). ``hardcover`` is (scope, token)."""
    from contextlib import AsyncExitStack

    from app.domain.catalog_network import CatalogGateway

    async with AsyncExitStack() as stack:
        requests = {}
        if hardcover:
            gateway = await stack.enter_async_context(
                CatalogGateway("hardcover", hardcover[0], hardcover[1])
            )
            requests["hardcover"] = gateway.request
        else:
            requests["hardcover:why"] = "no enabled Hardcover account in BiblioHound"
        gateway = await stack.enter_async_context(CatalogGateway("audible", "public"))
        requests["audible"] = gateway.request
        gateway = await stack.enter_async_context(
            CatalogGateway("wikidata", "public", request_interval=WIKIDATA_INTERVAL)
        )
        requests["wikidata"] = gateway.request
        return await lookup(query, requests)


# --- stored facts --------------------------------------------------------------------------


async def stored(db, work_ids) -> dict | None:
    """The newest stored lookup among a book's records (its family), or None."""
    from sqlalchemy import select

    from app.db.models import ProviderCache

    keys = [cache_key(w) for w in work_ids]
    rows = list(await db.scalars(select(ProviderCache).where(ProviderCache.key.in_(keys))))
    rows = [r for r in rows if (r.value or {}).get("version") == RECORD_VERSION]
    rows.sort(key=lambda r: r.fetched_at, reverse=True)
    return relabelled(dict(rows[0].value)) if rows else None


# The shared HTTP client's library-token text, stored by test.41 for a source's 403.
LIBRARY_TOKEN_403 = "This token cannot access the requested library or operation."
SOURCE_NAMES = {"hardcover": "Hardcover", "audible": "Audible", "wikidata": "Wikidata"}


def relabelled(record: dict) -> dict:
    """T42: a stored source failure shows that source's refusal, not
    the library-token wording earlier builds stored for any HTTP 403."""
    record["sources"] = [
        {**row, "detail": f"{SOURCE_NAMES.get(row.get('source'), row.get('source'))} refused "
                          "the request (HTTP 403)"}
        if row.get("detail") == LIBRARY_TOKEN_403 else row
        for row in record.get("sources") or []
    ]  # fmt: skip
    return record


async def query_for(db, work_id) -> Query | None:
    """T40: the catalog book as the sources must match it: its title,
    the longer titles its own records give (an edition's "Krondor: Tear of the Gods" for
    "Krondor"), its authors, ISBNs and ASINs, and the Hardcover record it is linked to."""
    from sqlalchemy import select

    from app.db.models import Version, Work, WorkMetadataSource
    from app.domain.book_identity import _identifiers
    from app.domain.work_graph import family_ids

    work = await db.get(Work, work_id)
    if work is None or not work.title:
        return None
    language = bm.lang_code(work.language) or "en"
    group = set(await db.scalars(family_ids(work.id))) | {work.id}
    titles, ids = [], set()
    for title, lang, values in await db.execute(
        select(Version.title, Version.language, Version.identifiers).where(
            Version.work_id.in_(group)
        )
    ):
        ids |= _identifiers([values])
        if title and (bm.lang_code(lang) or language) == language:
            titles.append(title)
    hardcover_ids = []
    for provider, external_id, snap in await db.execute(
        select(WorkMetadataSource.provider, WorkMetadataSource.external_id,
               WorkMetadataSource.snapshot).where(
            WorkMetadataSource.work_id.in_(group), WorkMetadataSource.accepted.is_(True)
        )
    ):  # fmt: skip
        if provider == "hardcover" and str(external_id).isdigit():
            hardcover_ids.append(str(external_id))
        if isinstance(snap, dict) and snap.get("title"):
            titles.append(str(snap["title"]))
    query = Query(work.title, [a for a in work.authors or [] if a], language=language)
    # A longer title counts only when it is this title with a subtitle.
    query.full_titles = sorted(
        {t for t in titles if _words(t) != _words(work.title) and short_title(t, query)}
    )
    query.isbns = sorted(i for i in ids if re.fullmatch(r"\d{9}[\dX]|\d{13}", i))
    query.asins = sorted(i for i in ids if re.fullmatch(r"B[0-9A-Z]{9}", i))
    query.hardcover_ids = sorted(set(hardcover_ids))[:1] if len(set(hardcover_ids)) == 1 else []
    return query


async def store(db, work_id, record: dict) -> None:
    from app.db.models import ProviderCache

    now = datetime.now(UTC)
    if any(pos for _, pos in record.get("series") or []):
        keep = KEEP_FOUND
    elif all(t["status"] in {"none", "skipped"} for t in record.get("sources") or []):
        keep = KEEP_NONE
    else:
        keep = KEEP_FAILED  # a source failed or was limited: ask again sooner
    key = cache_key(work_id)
    row = await db.get(ProviderCache, key)
    if row is None:
        db.add(ProviderCache(key=key, value=record, fetched_at=now, expires_at=now + keep))
    else:
        row.value, row.fetched_at, row.expires_at = record, now, now + keep


async def _hardcover_account(db):
    from sqlalchemy import select

    from app.db.models import CatalogAccount, User
    from app.security import decrypt_secrets

    rows = await db.execute(
        select(CatalogAccount, User)
        .join(User, User.id == CatalogAccount.user_id)
        .where(CatalogAccount.enabled.is_(True))
        .order_by((User.role == "admin").desc(), User.id)
        .limit(1)
    )
    row = rows.first()
    if row is None:
        return None
    account = row[0]
    try:
        return f"{account.user_id}:{account.generation}", decrypt_secrets(account.encrypted_token)[
            "token"
        ]
    except Exception:  # noqa: BLE001 - no usable token: Audible and Wikidata still answer
        return None


async def refresh_open_requests(limit: int = 15) -> int:
    """Periodic job: look up series facts for the books of open requests (and their
    collections) that have no fresh stored lookup. No transaction is held over the calls."""
    from sqlalchemy import select

    from app.db.models import AcquisitionIntent, AcquisitionTarget, ProviderCache, Work
    from app.db.session import session_factory

    now = datetime.now(UTC)
    async with session_factory()() as db:
        account = await _hardcover_account(db)
        works = list(
            await db.execute(
                select(Work.id, Work.title, Work.authors)
                .join(AcquisitionIntent, AcquisitionIntent.work_id == Work.id)
                .where(
                    AcquisitionIntent.id.in_(
                        select(AcquisitionTarget.intent_id).where(
                            AcquisitionTarget.state.not_in(["satisfied", "cancelled"])
                        )
                    )
                )
                .distinct()
                .limit(500)
            )
        )
        fresh = {
            r.key
            for r in await db.scalars(
                select(ProviderCache).where(
                    ProviderCache.key.in_([cache_key(w.id) for w in works]),
                    ProviderCache.expires_at > now,
                )
            )
            if (r.value or {}).get("version") == RECORD_VERSION
        }
    done = 0
    for work in works:
        if done >= limit:
            break
        if cache_key(work.id) in fresh or not work.title:
            continue
        async with session_factory()() as db:
            query = await query_for(db, work.id)
        if query is None:
            continue
        record = await gateway_lookup(query, account)
        async with session_factory()() as db, db.begin():
            await store(db, work.id, record)
        logger.info("Series facts for %r: %s", work.title, position_source(record))
        done += 1
    return done
