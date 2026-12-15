import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import generate_api_token, hash_token, lookup_hash
from app.models import SCOPE_PERMISSIONS, ClientToken, Permission, TokenScope, User
from app.oauth import SCOPES, api_token_scopes

URL = "/api/produce/urgent"
MILK = {
    "household_id": 1,
    "item_id": 17,
    "name": "Milk",
    "category_id": 4,
    "category_name": "Dairy",
}


async def _headers(db: AsyncSession, user: User, *permissions: Permission) -> dict[str, str]:
    raw = generate_api_token()
    db.add(
        ClientToken(
            user_id=user.id,
            token_hash=hash_token(raw),
            token_lookup=lookup_hash(raw),
            name="t",
            permissions=[p.value for p in permissions],
        )
    )
    await db.commit()
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture
async def auth(db: AsyncSession, test_user: User) -> dict[str, str]:
    return await _headers(db, test_user, Permission.rw_produce)


async def test_mark_list_clear(client: AsyncClient, auth: dict[str, str]) -> None:
    assert (await client.get(URL, headers=auth)).json() == {"categories": [], "items": []}
    assert (await client.post(URL, json=MILK, headers=auth)).status_code == 200

    body = (await client.get(URL, headers=auth)).json()
    assert body["categories"] == [{"household_id": 1, "id": 4, "name": "Dairy", "count": 1}]
    assert {k: body["items"][0][k] for k in MILK} == MILK

    for _ in range(2):  # clearing is idempotent
        assert (await client.delete(f"{URL}/1/17", headers=auth)).status_code == 204
    assert (await client.get(URL, headers=auth)).json() == {"categories": [], "items": []}


async def test_remark_updates_copies_without_duplicating(
    client: AsyncClient, auth: dict[str, str]
) -> None:
    first = (await client.post(URL, json=MILK, headers=auth)).json()
    renamed = MILK | {"name": "Oat milk", "category_id": 5, "category_name": "Vegan"}
    second = (await client.post(URL, json=renamed, headers=auth)).json()
    assert second["name"] == "Oat milk"
    assert second["created_at"] == first["created_at"]

    body = (await client.get(URL, headers=auth)).json()
    assert len(body["items"]) == 1
    assert [c["name"] for c in body["categories"]] == ["Vegan"]


async def test_categories_grouped_and_uncategorised_last(
    client: AsyncClient, auth: dict[str, str]
) -> None:
    for item in (
        {"household_id": 1, "item_id": 90, "name": "Batteries"},
        MILK,
        MILK | {"item_id": 23, "name": "Butter"},
        MILK | {"household_id": 2},
    ):
        assert (await client.post(URL, json=item, headers=auth)).status_code == 200

    body = (await client.get(URL, params={"household_id": 1}, headers=auth)).json()
    assert body["categories"] == [
        {"household_id": 1, "id": 4, "name": "Dairy", "count": 2},
        {"household_id": 1, "id": None, "name": None, "count": 1},
    ]
    assert len((await client.get(URL, headers=auth)).json()["items"]) == 4


async def test_requires_rw_produce(client: AsyncClient, db: AsyncSession, test_user: User) -> None:
    others = [p for p in Permission if p != Permission.rw_produce]
    wrong = await _headers(db, test_user, *others)
    for headers, status in ((wrong, 403), ({}, 401)):
        assert (await client.get(URL, headers=headers)).status_code == status
        assert (await client.post(URL, json=MILK, headers=headers)).status_code == status
        assert (await client.delete(f"{URL}/1/17", headers=headers)).status_code == status


async def test_rw_produce_grants_nothing_else(client: AsyncClient, auth: dict[str, str]) -> None:
    assert (await client.get("/api/notifications/", headers=auth)).status_code == 403
    resp = await client.post("/api/notifications/", json={"title": "x"}, headers=auth)
    assert resp.status_code == 403


async def test_products_are_per_account(
    client: AsyncClient, db: AsyncSession, auth: dict[str, str]
) -> None:
    other = User(id=str(uuid.uuid4()), sub="other", email="other@example.com", name="Other")
    db.add(other)
    await db.commit()
    other_auth = await _headers(db, other, Permission.rw_produce)

    await client.post(URL, json=MILK, headers=auth)
    assert (await client.get(URL, headers=other_auth)).json()["items"] == []
    await client.delete(f"{URL}/1/17", headers=other_auth)
    assert len((await client.get(URL, headers=auth)).json()["items"]) == 1


def test_full_token_from_before_rw_produce_keeps_all_mcp_scopes() -> None:
    stored = [p.value for p in SCOPE_PERMISSIONS[TokenScope.full] if p != Permission.rw_produce]
    token = ClientToken(scope=TokenScope.full, permissions=stored)
    assert api_token_scopes(token) == frozenset(SCOPES)
