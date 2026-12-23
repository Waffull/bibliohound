"""Item 2 (2026-12-14): members never choose a release; administrators still can."""

# ruff: noqa: F811

from uuid import uuid4

import pytest

from app.api.dependencies import RELEASE_CHOICE_REFUSED
from tests.integration.test_acquisition import catalog  # noqa: F401
from tests.integration.test_request_approvals import session_for

pytestmark = pytest.mark.integration

SEARCH, RESULT, OTHER = uuid4(), uuid4(), uuid4()
ROUTES = [
    ("post", f"/api/source-searches/{SEARCH}/results/{RESULT}/artifact", None),
    ("post", f"/api/source-searches/{SEARCH}/results/{RESULT}/download", None),
    ("get", f"/api/source-searches/{SEARCH}/results/{RESULT}/contents", None),
    ("post", f"/api/collection-reviews/{OTHER}/download", {}),
    ("post", "/api/sources/mam/releases/12345/artifact", None),
    ("get", f"/api/source-artifacts/{OTHER}/torrent", None),
    ("post", "/api/acquisition/selections", {}),
    ("post", f"/api/acquisition/selections/{OTHER}/pack-selections", {}),
]


async def call(client, method, path, body, work):
    url = path.format(work=work)
    headers = {"Idempotency-Key": str(uuid4())}
    if method == "get":
        return await client.get(url)
    return await client.post(url, json=body, headers=headers)


@pytest.mark.parametrize("role", ["member", "requester", "approver"])
async def test_members_cannot_choose_a_release_by_any_route(client, admin, catalog, role):
    created = await client.post(
        "/api/auth/users",
        json={
            "username": f"reader-{role}",
            "display_name": "Reader",
            "password": "a long reader password",
            "role": role,
        },
    )
    assert created.status_code == 201, created.text
    reader = await session_for(f"reader-{role}", "a long reader password")
    try:
        for method, path, body in ROUTES:
            response = await call(reader, method, path, body, catalog["work"])
            assert response.status_code == 403, (path, response.text)
            assert response.json()["detail"] == RELEASE_CHOICE_REFUSED, path
    finally:
        await reader.aclose()


async def test_administrators_keep_choosing_a_release(client, admin, catalog):
    for method, path, body in ROUTES:
        response = await call(client, method, path, body, catalog["work"])
        assert response.status_code != 403, (path, response.text)
    started = await call(
        client,
        "post",
        "/api/catalog/works/{work}/source-searches",
        {"medium": "audio"},
        catalog["work"],
    )
    assert started.status_code == 202, started.text
