"""T42: a metadata source's refusal names that source and quotes its
answer; stored lookups from test.41 show the source, not the library-token wording."""

import httpx
import pytest

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.http import JsonEndpoint
from app.domain.series_sources import LIBRARY_TOKEN_403, relabelled


async def test_named_service_reports_its_own_403():
    def handle(request):
        return httpx.Response(403, text="Please respect our robot policy https://w.wiki/4w")

    endpoint = JsonEndpoint(
        "https://query.wikidata.org", transport=httpx.MockTransport(handle), service="Wikidata"
    )
    async with endpoint:
        with pytest.raises(AdapterError) as error:
            await endpoint.request("GET", "sparql")
    assert error.value.kind == FailureKind.PERMISSION
    assert str(error.value) == (
        "Wikidata refused the request (HTTP 403): Please respect our robot policy https://w.wiki/4w"
    )


async def test_library_server_keeps_its_token_wording():
    endpoint = JsonEndpoint(
        "http://abs", "t", transport=httpx.MockTransport(lambda request: httpx.Response(403))
    )
    async with endpoint:
        with pytest.raises(AdapterError) as error:
            await endpoint.request("GET", "api/me")
    assert str(error.value) == LIBRARY_TOKEN_403


def test_stored_lookup_relabels_the_library_token_text():
    record = relabelled(
        {"sources": [{"source": "wikidata", "status": "failed", "detail": LIBRARY_TOKEN_403},
                     {"source": "hardcover", "status": "found", "detail": ""}]}
    )  # fmt: skip
    assert record["sources"][0]["detail"] == "Wikidata refused the request (HTTP 403)"
    assert record["sources"][1]["detail"] == ""


def test_token_pasted_with_bearer_prefix_is_sent_once():
    from app.adapters.http import bare_token

    assert bare_token("Bearer abc.def") == "abc.def"
    assert bare_token("  bearer   abc ") == "abc"
    assert bare_token("abc") == "abc"
    assert bare_token("Bearer ") is None and bare_token(None) is None


def test_replay_skips_hardcover_without_a_token():
    from app.domain.series_sources import DirectRequests

    direct = DirectRequests(hardcover_token="")
    requests = direct.requests()
    assert "hardcover" not in requests and requests["hardcover:why"] == "skipped (no token)"


async def test_replay_reports_a_refused_hardcover_token():
    from app.domain.series_sources import DirectRequests

    direct = DirectRequests(hardcover_token="Bearer stale")
    direct.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(401))
    )
    try:
        with pytest.raises(AdapterError) as error:
            await direct.requests()["hardcover"]("POST", "", json={"query": "{ me { id } }"})
    finally:
        await direct.close()
    assert str(error.value) == "token refused (HTTP 401); replace the Hardcover token"


def test_metadata_user_agent_carries_the_project_url(monkeypatch):
    from app.adapters.http import user_agent
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "build_version", "1.0.0")
    assert user_agent() == "BiblioHound/1.0.0 (+https://github.com/Waffull/bibliohound)"
    monkeypatch.setattr(get_settings(), "metadata_contact", "reader@books.example")
    assert user_agent() == "BiblioHound/1.0.0 (reader@books.example)"
