# ruff: noqa: E501
"""T40: the 95% measured on real book lists, live.

Sample: Hardcover's own lists, taken live: the most-read books of all time and the
most-read books released in the last two years, each split into fiction and nonfiction
by the book's top genre tags. A fixed seed picks the same books on a re-run while the lists
stay the same.

Per book, as the app sees it:
1. Series lookup, live (Hardcover, then Audible, then Wikidata; series_sources.lookup),
   asked the way a thin catalog asks: the short title (before any ":"), the full title
   when Hardcover gives a subtitle, the first author, and no ISBN, ASIN or Hardcover id.
   This is the hardest identification path. The truth is the sampled Hardcover book's own
   series list.
2. Matcher (book_match.match) on the release-name styles in measure.py, built from the
   real title, authors and true series. It decides with only the looked-up facts: series
   and position from the lookup, and siblings from the looked-up series table.

Numbers:
- lookup: position found and right / wrong (another book's position or series = wrong
  identity) / found nothing / standalone right (no series found, none in truth);
- right release accepted: the requested book's names are accepted (downloaded; an
  unconfirmed series number counts, as the decided rule downloads it with a note);
- wrong release refused: other books' names are refused.

Run (needs the network; the Hardcover token comes from REPLAY_HARDCOVER_TOKEN, or the
proxy injects one):
    PYTHONPATH=services python fork/tools/measure_live.py [--per 30] [--seed 40] [--show 20]
"""

import asyncio
import os
import random
import re
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(__file__))

from measure import _main, book_cases  # noqa: E402

from app.domain import book_match as bm  # noqa: E402
from app.domain import series_sources  # noqa: E402
from app.domain.book_match import Book, Candidate, match  # noqa: E402

NONFICTION = {
    "nonfiction", "non-fiction", "history", "memoir", "biography", "autobiography",
    "self help", "self-help", "business", "psychology", "philosophy", "politics",
    "economics", "true crime", "health", "personal development", "science & math",
    "essays", "popular science", "religion", "sociology", "travel", "cooking",
    "parenting", "productivity", "personal finance", "education", "nature",
}  # fmt: skip
FICTION = {
    "fiction", "fantasy", "science fiction", "romance", "mystery", "thriller", "horror",
    "literary fiction", "young adult", "historical fiction", "dystopian", "classics",
    "adventure", "litrpg", "science fiction & fantasy", "contemporary", "crime",
    "literature & fiction", "middle grade", "graphic novels", "comics", "romantasy",
}  # fmt: skip

LIST = """query($where: books_bool_exp!, $limit: Int!, $offset: Int!) {
  books(where: $where, order_by: {users_count: desc}, limit: $limit, offset: $offset) {
    id title subtitle release_year users_count cached_tags
    contributions(limit: 3) { contribution author { name } }
    book_series(where: {series: {canonical_id: {_is_null: true}}}) {
      position details series { name is_completed books_count } } } }"""


def kind(tags) -> str | None:
    genres = [str(t.get("tag", "")).lower() for t in (tags or {}).get("Genre") or []][:4]
    nf, fi = sum(g in NONFICTION for g in genres), sum(g in FICTION for g in genres)
    if nf and not fi:
        return "nonfiction"
    if fi and not nf:
        return "fiction"
    return None  # mixed or untagged: left out (the tags cannot say)


def truth(book, whole=True):
    """The book's own series: (name, position). ``whole``: only book numbers a release name
    would carry (1, 2, ...; not 0 or 4.5); else every position (for checking the lookup)."""
    out = []
    for s in book.get("book_series") or []:
        pos, details = s.get("position"), str(s.get("details") or "")
        if pos is None or (details and details != str(pos).rstrip("0").rstrip(".")):
            continue
        if whole and (float(pos) != int(float(pos)) or float(pos) < 1):
            continue
        p = float(pos)
        out.append((s["series"]["name"], str(int(p)) if p == int(p) else str(p)))
    return out


def same_series(a, b):
    wa = [w for w in bm.tokens(_main(a)) if w not in {"the", "series", "saga", "trilogy"}]
    wb = [w for w in bm.tokens(_main(b)) if w not in {"the", "series", "saga", "trilogy"}]
    return bool(wa) and (wa == wb or set(wa) <= set(wb) or set(wb) <= set(wa))


async def sample(direct, per, seed):
    hc = direct.requests()["hardcover"]

    async def page(where, offset):
        data = await hc("POST", "v1/graphql", json={"query": LIST, "variables": {
            "where": where, "limit": 100, "offset": offset}})  # fmt: skip
        return (data.get("data") or {}).get("books") or []

    year = time.gmtime().tm_year
    lists = {
        "popular": {"users_count": {"_gt": 300}},
        "recent": {"users_count": {"_gt": 40}, "release_year": {"_gte": year - 1}},
    }
    rng = random.Random(seed)
    chosen = []
    for list_name, where in lists.items():
        pool = {"fiction": [], "nonfiction": []}
        for offset in range(0, 1000, 100):
            for b in await page(where, offset):
                authors = [c["author"]["name"] for c in b.get("contributions") or []
                           if c.get("author") and c.get("contribution") in (None, "Author")]  # fmt: skip
                k = kind(b.get("cached_tags"))
                if k and authors and b.get("title") and re.search(r"[A-Za-z]", b["title"]):
                    pool[k].append({**b, "authors": authors[:2], "list": list_name, "kind": k})
            if all(len(v) >= 4 * per for v in pool.values()):
                break
        for books in pool.values():
            chosen.extend(rng.sample(books, min(per, len(books))))
    return chosen


async def run(per, seed, show):
    token = os.environ.get("REPLAY_HARDCOVER_TOKEN") or "proxy"
    direct = series_sources.DirectRequests(hardcover_token=token)
    books = await sample(direct, per, seed)
    print(f"Sample: {len(books)} books from Hardcover's lists (seed {seed}): "
          + ", ".join(f"{k} {v}" for k, v in sorted(Counter((b['list'], b['kind']) for b in books).items())))  # fmt: skip
    look = Counter()
    lookup_rows = []
    tally = Counter()
    misses = []
    requests = direct.requests()
    for n, b in enumerate(books, 1):
        title = b["title"].strip()
        main = _main(title)
        sub = (b.get("subtitle") or "").strip()
        full = [f"{main}: {sub}"] if sub else ([title] if title != main else [])
        query = series_sources.Query(main, b["authors"][:1], full_titles=full)
        record = await series_sources.lookup(query, requests)
        true, every = truth(b), truth(b, whole=False)
        found = record.get("series") or []
        if every and found:
            hit = [(n_, p) for n_, p in found if any(same_series(n_, t) for t, _ in every)]
            right = [h for h in hit if any(same_series(h[0], t) and h[1] == tp for t, tp in every)]
            verdict = "position right" if right else ("WRONG position" if hit else "WRONG series")
        elif every:
            verdict = "found nothing (series book)"
        elif found:
            verdict = "WRONG: series for a standalone"
        else:
            verdict = "standalone right"
        look[(b["kind"], verdict)] += 1
        look[("all", verdict)] += 1
        lookup_rows.append((b["list"], b["kind"], title, b["authors"][0], true, found,
                            series_sources.position_source(record), verdict))  # fmt: skip
        # The matcher decides with the looked-up facts only.
        sibs = []
        for table in (record.get("members") or {}).values():
            sibs.extend(t for p, t in sorted(table.items()) if bm.tokens(t) != bm.tokens(title)
                        and bm.tokens(t) != bm.tokens(full[0] if full else ""))  # fmt: skip
        sibs = list(dict.fromkeys(sibs))[:6]
        alternates = [
            t for t in [record.get("title"), *full] if t and bm.tokens(t) != bm.tokens(main)
        ]
        series = [(nm, str(p)) for nm, p in found if p]
        known_book = Book(main, b["authors"], series=series, siblings=sibs, language="en",
                          alternate_titles=alternates)  # fmt: skip
        thin_book = Book(
            main, b["authors"], siblings=sibs, language="en", alternate_titles=alternates
        )
        rows = book_cases(
            main,
            b["authors"],
            true[0] if true else None,
            sibs,
            b["kind"],
            books={"looked-up facts": known_book, "no series data": thin_book},
        )
        for facts, book in (("looked-up facts", known_book), ("no series data", thin_book)):
            for whole in full:  # the title with its subtitle, as many releases carry it
                rows.append(
                    (b["kind"], facts, "full title", book, f"{b['authors'][0]} - {whole}", True)
                )
                rows.append(
                    (
                        b["kind"],
                        facts,
                        "full title",
                        book,
                        f"{whole} by {b['authors'][0]} [EPUB]",
                        True,
                    )
                )
        for _genre, facts, family, book, name, expected in rows:
            v = match(Candidate(name), book, languages=False)
            ok = v.accepted is expected
            side = "right" if expected else "wrong"
            for key in (facts, f"{facts}|{b['kind']}", f"{facts}|{b['list']}", f"family:{family}"):
                tally[(side, key, ok)] += 1
            if not ok:
                misses.append((side, facts, family, title, name, v.reason))
        print(f"  [{n}/{len(books)}] {title[:50]!r}: {verdict}", file=sys.stderr, flush=True)
    await direct.close()

    print("Series lookup (short title + author; no ISBN):")
    for scope in ("all", "fiction", "nonfiction"):
        row = {v: c for (k, v), c in look.items() if k == scope}
        total = sum(row.values())
        print(f"  {scope} ({total}): " + ", ".join(f"{v} {c}" for v, c in sorted(row.items())))
    wrong = [r for r in lookup_rows if r[-1].startswith(("WRONG", "found nothing"))]
    for r in wrong:
        print(f"    {r[-1]}: {r[2]!r} by {r[3]}; truth {r[4]}; found {r[5]} via {r[6]}")
    print("Matcher on real titles:")
    for side, label in (("right", "right release accepted"), ("wrong", "wrong release refused")):
        for facts in ("looked-up facts", "no series data"):
            for sub in ("", "|fiction", "|nonfiction", "|popular", "|recent"):
                key = facts + sub
                good, bad = tally[(side, key, True)], tally[(side, key, False)]
                if good + bad:
                    print(
                        f"  {label} ({key.replace('|', ', ')}): {good} of {good + bad} = {100 * good / (good + bad):.1f}%"
                    )
    fams = sorted({k[1] for k in tally if k[1].startswith("family:")})
    print("  misses by style or kind:")
    for key in fams:
        for side in ("right", "wrong"):
            if bad := tally[(side, key, False)]:
                print(f"    {side} {key[7:]}: {bad} of {bad + tally[(side, key, True)]}")
    for row in misses[:show]:
        print("    MISS", row)
    return look, tally, misses, lookup_rows


def arg(name, default):
    return int(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


if __name__ == "__main__":
    asyncio.run(run(arg("--per", 30), arg("--seed", 40), arg("--show", 20)))
