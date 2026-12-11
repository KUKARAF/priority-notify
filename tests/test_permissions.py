"""Granular token permissions: legacy scope mapping, enforcement, PATCH, backfill, MCP."""

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import null, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import hash_token, lookup_hash
from app.config import get_settings
from app.database import backfill_token_permissions
from app.main import app
from app.models import (
    ALL_PERMISSIONS,
    SCOPE_PERMISSIONS,
    ClientToken,
    Permission,
    TokenScope,
    User,
)
from app.oauth import SCOPES, api_token_scopes
from tests.conftest import engine

INSUFFICIENT = "Token permissions insufficient for this operation"


async def _make_token(
    client: AsyncClient,
    session_cookie: str,
    *,
    scope: str | None = None,
    permissions: list[str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "perm test"}
    if scope is not None:
        body["scope"] = scope
    if permissions is not None:
        body["permissions"] = permissions
    resp = await client.post("/api/tokens/", json=body, cookies={"session": session_cookie})
    assert resp.status_code == 201
    return resp.json()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- Legacy scope mapping (permissions IS NULL) ---


@pytest.mark.parametrize("scope", list(TokenScope))
def test_effective_permissions_legacy_mapping(scope: TokenScope) -> None:
    token = ClientToken(scope=scope, permissions=None)
    assert token.effective_permissions == SCOPE_PERMISSIONS[scope]


def test_effective_permissions_explicit_overrides_scope() -> None:
    token = ClientToken(scope=TokenScope.read, permissions=["write_notifications"])
    assert token.effective_permissions == frozenset({Permission.write_notifications})


def test_effective_permissions_empty_list_grants_nothing() -> None:
    token = ClientToken(scope=TokenScope.full, permissions=[])
    assert token.effective_permissions == frozenset()


async def test_legacy_token_row_keeps_permissions_null(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _make_token(client, session_cookie, scope="read")
    # The response fills in the concrete list, but the row stays legacy (NULL).
    assert data["permissions"] == ["read_notifications"]
    row = (await db.execute(select(ClientToken).where(ClientToken.id == data["id"]))).scalar_one()
    assert row.permissions is None
    assert row.effective_permissions == SCOPE_PERMISSIONS[TokenScope.read]


# Per-endpoint enforcement for legacy tokens: exactly the mapped permissions, no more.
_MATRIX_OPERATIONS = ("get", "post", "delete", "link_post", "link_get")


async def _run_matrix(
    client: AsyncClient, headers: dict[str, str], cookies: dict[str, str], note_id: str
) -> dict[str, int]:
    auth: dict[str, Any] = {"headers": headers, "cookies": cookies}
    return {
        "get": (await client.get("/api/notifications/", **auth)).status_code,
        "post": (await client.post("/api/notifications/", json={"title": "x"}, **auth)).status_code,
        "delete": (await client.delete(f"/api/notifications/{note_id}", **auth)).status_code,
        "link_post": (
            await client.post("/api/onetime-links/", json={"name": "matrix"}, **auth)
        ).status_code,
        "link_get": (await client.get("/api/onetime-links/", **auth)).status_code,
    }


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("read", (200, 403, 403, 403, 403)),
        ("write", (403, 201, 403, 403, 403)),
        ("delete", (403, 403, 204, 403, 403)),
        ("full", (200, 201, 204, 201, 200)),
    ],
)
async def test_legacy_scope_enforcement_matrix(
    client: AsyncClient, test_user: User, session_cookie: str, scope: str, expected: tuple[int, ...]
) -> None:
    data = await _make_token(client, session_cookie, scope=scope)
    assert data["permissions"] == sorted(p.value for p in SCOPE_PERMISSIONS[TokenScope(scope)])
    seed = await client.post(
        "/api/notifications/", json={"title": "seed"}, cookies={"session": session_cookie}
    )
    assert seed.status_code == 201

    results = await _run_matrix(client, _bearer(data["token"]), {}, seed.json()["id"])
    assert tuple(results[op] for op in _MATRIX_OPERATIONS) == expected


async def test_session_cookie_is_unrestricted(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    seed = await client.post(
        "/api/notifications/", json={"title": "seed"}, cookies={"session": session_cookie}
    )
    results = await _run_matrix(client, {}, {"session": session_cookie}, seed.json()["id"])
    assert tuple(results[op] for op in _MATRIX_OPERATIONS) == (200, 201, 204, 201, 200)


async def test_403_detail_is_permission_wording(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(client, session_cookie, scope="write")
    resp = await client.get("/api/notifications/", headers=_bearer(data["token"]))
    assert resp.status_code == 403
    assert resp.json()["detail"] == INSUFFICIENT


# --- Granular tokens ---


async def test_create_token_with_granular_permissions(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    perms = ["write_notifications", "create_onetime_links"]
    data = await _make_token(client, session_cookie, permissions=perms)
    assert data["permissions"] == perms
    # The legacy scope column keeps its default and is ignored for enforcement.
    assert data["scope"] == "write"
    row = (await db.execute(select(ClientToken).where(ClientToken.id == data["id"]))).scalar_one()
    assert row.permissions == perms


async def test_granular_enforcement_matches_granted_set(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(
        client, session_cookie, permissions=["write_notifications", "create_onetime_links"]
    )
    h = _bearer(data["token"])
    seed = await client.post(
        "/api/notifications/", json={"title": "seed"}, cookies={"session": session_cookie}
    )
    note_id = seed.json()["id"]

    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 201
    link = await client.post("/api/onetime-links/", json={"name": "l"}, headers=h)
    assert link.status_code == 201

    for resp in (
        await client.get("/api/notifications/", headers=h),
        await client.patch(f"/api/notifications/{note_id}", json={"status": "read"}, headers=h),
        await client.delete(f"/api/notifications/{note_id}", headers=h),
        await client.get("/api/onetime-links/", headers=h),
        await client.delete(f"/api/onetime-links/{link.json()['id']}", headers=h),
    ):
        assert resp.status_code == 403
        assert resp.json()["detail"] == INSUFFICIENT


async def test_permissions_override_legacy_scope(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(
        client, session_cookie, scope="read", permissions=["write_notifications"]
    )
    assert data["scope"] == "read"
    assert data["permissions"] == ["write_notifications"]
    h = _bearer(data["token"])
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 201
    assert (await client.get("/api/notifications/", headers=h)).status_code == 403


async def test_empty_permissions_grant_nothing(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(client, session_cookie, permissions=[])
    assert data["permissions"] == []
    h = _bearer(data["token"])
    assert (await client.get("/api/notifications/", headers=h)).status_code == 403
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 403
    assert (
        await client.post("/api/onetime-links/", json={"name": "l"}, headers=h)
    ).status_code == 403


async def test_unknown_permission_rejected(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    resp = await client.post(
        "/api/tokens/",
        json={"name": "bad", "permissions": ["not_a_permission"]},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 422


# --- PATCH /api/tokens/{token_id} ---


async def test_patch_grants_and_revokes_immediately(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(client, session_cookie, permissions=["read_notifications"])
    token_id = data["id"]
    h = _bearer(data["token"])
    cookies = {"session": session_cookie}

    assert (await client.get("/api/notifications/", headers=h)).status_code == 200
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 403

    resp = await client.patch(
        f"/api/tokens/{token_id}",
        json={"permissions": ["read_notifications", "write_notifications"]},
        cookies=cookies,
    )
    assert resp.status_code == 200
    assert resp.json()["permissions"] == ["read_notifications", "write_notifications"]
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 201

    # Revoke read again: takes effect on the very next request.
    resp = await client.patch(
        f"/api/tokens/{token_id}", json={"permissions": ["write_notifications"]}, cookies=cookies
    )
    assert resp.status_code == 200
    assert resp.json()["permissions"] == ["write_notifications"]
    assert (await client.get("/api/notifications/", headers=h)).status_code == 403
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 201


async def test_patch_legacy_token_replaces_scope_mapping(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(client, session_cookie, scope="read")
    h = _bearer(data["token"])
    assert (await client.get("/api/notifications/", headers=h)).status_code == 200

    resp = await client.patch(
        f"/api/tokens/{data['id']}",
        json={"permissions": ["write_notifications"]},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 200
    # The coarse scope no longer applies once permissions are set.
    assert (await client.get("/api/notifications/", headers=h)).status_code == 403
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 201


async def test_patch_foreign_or_missing_token_404(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    other = User(id=str(uuid.uuid4()), sub="other-sub", email="other@example.com", name="Other")
    db.add(other)
    await db.commit()
    plaintext = "foreign-token-plaintext-000000000000"
    foreign = ClientToken(
        user_id=other.id,
        token_hash=hash_token(plaintext),
        token_lookup=lookup_hash(plaintext),
        name="Foreign",
        scope=TokenScope.read,
    )
    db.add(foreign)
    await db.commit()
    await db.refresh(foreign)

    cookies = {"session": session_cookie}
    resp = await client.patch(
        f"/api/tokens/{foreign.id}", json={"permissions": []}, cookies=cookies
    )
    assert resp.status_code == 404
    resp = await client.patch("/api/tokens/nonexistent", json={"permissions": []}, cookies=cookies)
    assert resp.status_code == 404


async def test_patch_requires_session_or_management_key(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(client, session_cookie, permissions=["read_notifications"])
    body = {"permissions": ["write_notifications"]}
    # Anonymous
    assert (await client.patch(f"/api/tokens/{data['id']}", json=body)).status_code == 401
    # A client API token is not a management credential.
    resp = await client.patch(
        f"/api/tokens/{data['id']}", json=body, headers=_bearer(data["token"])
    )
    assert resp.status_code == 401


async def test_management_key_create_patch_delete_with_permissions(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    mgmt = (
        await client.post("/api/tokens/management-key", cookies={"session": session_cookie})
    ).json()["key"]
    h = _bearer(mgmt)

    created = await client.post(
        "/api/tokens/", json={"name": "prog", "permissions": ["read_notifications"]}, headers=h
    )
    assert created.status_code == 201
    assert created.json()["permissions"] == ["read_notifications"]
    token_id = created.json()["id"]

    patched = await client.patch(
        f"/api/tokens/{token_id}", json={"permissions": ["write_notifications"]}, headers=h
    )
    assert patched.status_code == 200
    assert patched.json()["permissions"] == ["write_notifications"]

    assert (await client.delete(f"/api/tokens/{token_id}", headers=h)).status_code == 204


# --- Startup backfill migration ---


async def test_backfill_fills_legacy_rows_and_is_idempotent(
    db: AsyncSession, test_user: User
) -> None:
    legacy: dict[TokenScope, ClientToken] = {}
    for scope in TokenScope:
        plaintext = f"legacy-{scope.value}-plaintext-000000000000"
        row = ClientToken(
            user_id=test_user.id,
            token_hash=hash_token(plaintext),
            token_lookup=lookup_hash(plaintext),
            name=f"legacy {scope.value}",
            scope=scope,
            # Pre-migration rows carry true SQL NULL (the column was added nullable).
            # NB: plain Python None would persist as JSON 'null' text, which the
            # backfill's `permissions IS NULL` predicate deliberately does not match.
            permissions=null(),
        )
        db.add(row)
        legacy[scope] = row
    # Rows that already carry permissions must not be touched (including an empty list).
    granular = ClientToken(
        user_id=test_user.id,
        token_hash=hash_token("granular-plaintext-000000000000"),
        token_lookup=lookup_hash("granular-plaintext-000000000000"),
        name="granular",
        scope=TokenScope.full,
        permissions=["read_notifications"],
    )
    empty = ClientToken(
        user_id=test_user.id,
        token_hash=hash_token("empty-plaintext-000000000000000"),
        token_lookup=lookup_hash("empty-plaintext-000000000000000"),
        name="empty",
        scope=TokenScope.write,
        permissions=[],
    )
    db.add_all([granular, empty])
    await db.commit()

    async with engine.begin() as conn:
        await backfill_token_permissions(conn)

    for scope, row in legacy.items():
        await db.refresh(row)
        assert row.permissions == sorted(p.value for p in SCOPE_PERMISSIONS[scope])
    await db.refresh(granular)
    await db.refresh(empty)
    assert granular.permissions == ["read_notifications"]
    assert empty.permissions == []

    # Second run is a no-op.
    async with engine.begin() as conn:
        await backfill_token_permissions(conn)
    for scope, row in legacy.items():
        await db.refresh(row)
        assert row.permissions == sorted(p.value for p in SCOPE_PERMISSIONS[scope])
    await db.refresh(granular)
    await db.refresh(empty)
    assert granular.permissions == ["read_notifications"]
    assert empty.permissions == []


async def test_backfilled_token_enforcement_unchanged(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _make_token(client, session_cookie, scope="write")
    # Simulate a row predating the permissions column: true SQL NULL.
    await db.execute(
        text("UPDATE client_tokens SET permissions = NULL WHERE id = :id"),
        {"id": data["id"]},
    )
    await db.commit()
    async with engine.begin() as conn:
        await backfill_token_permissions(conn)

    row = (
        await db.execute(
            select(ClientToken)
            .where(ClientToken.id == data["id"])
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert row.permissions == ["write_notifications"]
    h = _bearer(data["token"])
    assert (
        await client.post("/api/notifications/", json={"title": "x"}, headers=h)
    ).status_code == 201
    assert (await client.get("/api/notifications/", headers=h)).status_code == 403


# --- MCP coherence (oauth.api_token_scopes) ---


def test_api_token_scopes_full_legacy() -> None:
    token = ClientToken(scope=TokenScope.full, permissions=None)
    assert api_token_scopes(token) == frozenset(SCOPES)


def test_api_token_scopes_all_permissions_equals_full() -> None:
    token = ClientToken(scope=TokenScope.write, permissions=[p.value for p in ALL_PERMISSIONS])
    assert api_token_scopes(token) == frozenset(SCOPES)


@pytest.mark.parametrize(
    ("permissions", "expected"),
    [
        (["read_notifications"], {"notifications:read", "user.profile:read"}),
        (["write_notifications"], {"notifications:write", "user.profile:read"}),
        (["delete_notifications"], {"notifications:delete", "user.profile:read"}),
        (["create_onetime_links", "manage_onetime_links"], {"user.profile:read"}),
        ([], set()),
        (
            ["read_notifications", "write_notifications", "delete_notifications"],
            {
                "notifications:read",
                "notifications:write",
                "notifications:delete",
                "user.profile:read",
            },
        ),
    ],
)
def test_api_token_scopes_mapping(permissions: list[str], expected: set[str]) -> None:
    token = ClientToken(scope=TokenScope.write, permissions=permissions)
    assert api_token_scopes(token) == frozenset(expected)


@pytest.fixture
async def mcp_client(client: AsyncClient) -> AsyncGenerator[AsyncClient]:
    app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(
        update={"MCP_ENABLED": True, "PUBLIC_URL": "http://test"}
    )
    yield client


async def _call(client: AsyncClient, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    resp = await client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=_bearer(token),
    )
    assert resp.status_code == 200
    result: dict[str, Any] = resp.json()["result"]
    return result


async def test_granular_token_mcp_access(
    mcp_client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(mcp_client, session_cookie, permissions=["write_notifications"])
    token = data["token"]

    result = await _call(mcp_client, token, "send_notification", title="via granular")
    assert result["isError"] is False

    result = await _call(mcp_client, token, "list_notifications")
    assert result["isError"] is True
    assert "notifications:read" in result["content"][0]["text"]

    result = await _call(mcp_client, token, "delete_notification", notification_id="x")
    assert result["isError"] is True
    assert "notifications:delete" in result["content"][0]["text"]

    # user.profile:read comes with any held permission.
    result = await _call(mcp_client, token, "whoami")
    assert result["structuredContent"]["email"] == "test@example.com"


async def test_onetime_only_token_mcp_has_profile_only(
    mcp_client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(
        mcp_client, session_cookie, permissions=["create_onetime_links", "manage_onetime_links"]
    )
    token = data["token"]
    result = await _call(mcp_client, token, "whoami")
    assert result["isError"] is False
    result = await _call(mcp_client, token, "send_notification", title="nope")
    assert result["isError"] is True
    assert "notifications:write" in result["content"][0]["text"]


async def test_patch_changes_mcp_access_immediately(
    mcp_client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _make_token(mcp_client, session_cookie, permissions=["write_notifications"])
    token = data["token"]
    assert (await _call(mcp_client, token, "list_notifications"))["isError"] is True

    resp = await mcp_client.patch(
        f"/api/tokens/{data['id']}",
        json={"permissions": ["write_notifications", "read_notifications"]},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 200
    assert (await _call(mcp_client, token, "list_notifications"))["isError"] is False
    assert (await _call(mcp_client, token, "send_notification", title="still"))["isError"] is False
