"""T35: the search goes wide to narrow with off-ramps."""

import asyncio
from types import SimpleNamespace

from app.domain.source_queries import book_queries, default_query


def work(title, authors):
    return SimpleNamespace(title=title, authors=authors)


def test_first_pass_is_main_title_and_author_last_name():
    assert default_query(work("James", ["Percival Everett"])) == "James Everett"
    assert default_query(work("Dark Age (1 of 3) [Dramatized Adaptation]", ["Pierce Brown"])) == (
        "Dark Age Brown"
    )
    assert default_query(work("Storm Front", ["Full Cast", "Jim Butcher"])) == "Storm Front Butcher"
    assert default_query(work("Anonymous Tales", [])) == "Anonymous Tales"
    marketing = "Murder at the Winter Fair: An utterly gripping historical cozy murder mystery"
    assert default_query(work(marketing, ["T E Kinsey"])) == "Murder at the Winter Fair Kinsey"


def test_passes_go_wide_to_narrow_then_title_alone_last():
    book = {
        "title": "Krondor",
        "authors": ["Raymond E. Feist"],
        "series": [{"name": "The Riftwar Legacy", "position": "1"}],
    }
    context = {"alternate_titles": ["Krondor: Tear of the Gods", "Kroondor"]}
    assert book_queries(book, "Krondor Feist", context) == [
        "Krondor Feist",  # 1. main title + last name
        "Krondor Raymond E Feist",  # 2. narrower: full author name
        "Kroondor Feist",  # 3. another edition's title + last name
        "Krondor",  # 4. the title alone, last (series names run as their own queries)
    ]
    assert book_queries(book, "krondor m4b") == ["krondor m4b"]  # a typed query stays


def test_off_ramps(monkeypatch):
    from app.domain import book_sources

    async def unit_ok(*args, **kwargs):
        return True

    monkeypatch.setattr(book_sources, "update_unit", unit_ok)
    payload = {
        "work": {"title": "James", "authors": ["Percival Everett"]},
        "query": "James Everett",
        "offset": 0,
        "match_context": {},
        "query_plan": {"queries": []},
    }
    asked = []

    def rel(name):
        return SimpleNamespace(title=name, raw_title=name, authors=[], isbn=None, language=None,
                               details={})  # fmt: skip

    async def run(pages):
        asked.clear()

        async def fetch(query, offset):
            asked.append(query)
            return pages.get(query, []), 1

        return await book_sources.search_with_fallback(
            "op", "s", "t", "u", {}, payload, fetch, lambda r: not r
        )

    # Off-ramp 1, nothing at all: skip the narrower full-name pass, go wider (title alone).
    found = asyncio.run(run({"James": [rel("Percival Everett - James (2024) [m4b]")]}))
    assert asked == ["James Everett", "James"]
    assert found[0][0].title.startswith("Percival Everett")
    # Off-ramp 1, results but none viable: narrow with the full name, then the title alone.
    asyncio.run(run({"James Everett": [rel("James Patterson - Alex Cross")]}))
    assert asked == ["James Everett", "James Percival Everett", "James"]
    # Off-ramp 2, found on the first pass: no further passes.
    asyncio.run(run({"James Everett": [rel("Percival Everett - James")]}))
    assert asked == ["James Everett"]
