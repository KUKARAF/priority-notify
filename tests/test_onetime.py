"""One-time links: CRUD permissions, redemption, expiry, notify-on-open, limits.
Extension behavior (balances, top-ups, soft revoke, analytics) lives in
test_onetime_extension.py."""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import lookup_hash
from app.config import get_settings
from app.models import Notification, OneTimeLink, Priority, Status, User
from app.routes import onetime
from app.sse import broker

INSUFFICIENT = "Token permissions insufficient for this operation"


async def _create_link(
    client: AsyncClient, session_cookie: str, **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "Test link", **overrides}
    resp = await client.post("/api/onetime-links/", json=body, cookies={"session": session_cookie})
    assert resp.status_code == 201
    data: dict[str, Any] = resp.json()
    return data


def _secret(data: dict[str, Any]) -> str:
    return data["url"].rsplit("/l/", 1)[1]


async def _make_token(client: AsyncClient, session_cookie: str, permissions: list[str]) -> str:
    resp = await client.post(
        "/api/tokens/",
        json={"name": "onetime tester", "permissions": permissions},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 201
    token: str = resp.json()["token"]
    return token


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _get_link(db: AsyncSession, link_id: str) -> OneTimeLink:
    return (await db.execute(select(OneTimeLink).where(OneTimeLink.id == link_id))).scalar_one()


async def _notifications(db: AsyncSession, user_id: str) -> list[Notification]:
    result = await db.execute(select(Notification).where(Notification.user_id == user_id))
    return list(result.scalars().all())


# --- Creation: auth and response shape ---


async def test_create_link_requires_create_permission(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    # Anonymous
    assert (await client.post("/api/onetime-links/", json={"name": "x"})).status_code == 401

    # read/write/manage-only tokens must not create links
    for perms in (
        ["read_notifications"],
        ["write_notifications"],
        ["manage_onetime_links"],
    ):
        token = await _make_token(client, session_cookie, perms)
        resp = await client.post("/api/onetime-links/", json={"name": "x"}, headers=_bearer(token))
        assert resp.status_code == 403
        assert resp.json()["detail"] == INSUFFICIENT

    # Granted permission (and session) can create
    token = await _make_token(client, session_cookie, ["create_onetime_links"])
    resp = await client.post("/api/onetime-links/", json={"name": "x"}, headers=_bearer(token))
    assert resp.status_code == 201
    assert (await _create_link(client, session_cookie))["id"]


async def test_create_returns_url_once_and_stores_only_hash(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie, name="Vault door")
    secret = _secret(data)
    assert data["url"] == f"{get_settings().public_url}/l/{secret}"
    assert len(secret) >= 32
    assert data["name"] == "Vault door"
    assert data["notify_on_open"] is False
    assert data["notify_priority"] == "low"
    assert data["redeemed_at"] is None

    row = await _get_link(db, data["id"])
    assert row.secret_lookup == lookup_hash(secret)
    # No column anywhere in the row holds the plaintext secret or the full URL.
    for column in OneTimeLink.__table__.columns:
        value = str(getattr(row, column.name))
        assert secret not in value
        assert data["url"] not in value

    # Default expiry is 7 days out.
    created_at = datetime.fromisoformat(data["created_at"])
    expires_at = datetime.fromisoformat(data["expires_at"])
    assert timedelta(hours=167) < expires_at - created_at < timedelta(hours=169)


async def test_create_custom_expiry(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie, expires_in_hours=1)
    created_at = datetime.fromisoformat(data["created_at"])
    expires_at = datetime.fromisoformat(data["expires_at"])
    assert timedelta(minutes=55) < expires_at - created_at < timedelta(minutes=65)


@pytest.mark.parametrize("hours", [0, -1, 8761])
async def test_expires_in_hours_validation_rejects_out_of_range(
    client: AsyncClient, test_user: User, session_cookie: str, hours: int
) -> None:
    resp = await client.post(
        "/api/onetime-links/",
        json={"name": "x", "expires_in_hours": hours},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("hours", [1, 8760])
async def test_expires_in_hours_bounds_accepted(
    client: AsyncClient, test_user: User, session_cookie: str, hours: int
) -> None:
    resp = await client.post(
        "/api/onetime-links/",
        json={"name": "x", "expires_in_hours": hours},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 201


# --- Listing ---


async def test_list_links_requires_manage_permission(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    assert (await client.get("/api/onetime-links/")).status_code == 401
    for perms in (
        [],
        ["read_notifications"],
        ["write_notifications"],
        ["create_onetime_links"],
    ):
        token = await _make_token(client, session_cookie, perms)
        resp = await client.get("/api/onetime-links/", headers=_bearer(token))
        assert resp.status_code == 403
        assert resp.json()["detail"] == INSUFFICIENT
    token = await _make_token(client, session_cookie, ["manage_onetime_links"])
    assert (await client.get("/api/onetime-links/", headers=_bearer(token))).status_code == 200


async def test_list_returns_own_links_without_secrets(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    mine = await _create_link(client, session_cookie, name="Mine")
    other = User(id=str(uuid.uuid4()), sub="other-sub", email="other@example.com", name="Other")
    db.add(other)
    await db.commit()
    foreign = OneTimeLink(
        user_id=other.id,
        name="Foreign",
        secret_lookup=lookup_hash("foreign-secret"),
        expires_at=_utcnow() + timedelta(hours=1),
    )
    db.add(foreign)
    await db.commit()

    resp = await client.get("/api/onetime-links/", cookies={"session": session_cookie})
    assert resp.status_code == 200
    items = resp.json()
    assert [item["id"] for item in items] == [mine["id"]]
    assert "url" not in items[0]
    assert "secret_lookup" not in items[0]
    assert _secret(mine) not in resp.text


async def test_list_newest_first(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    older = await _create_link(client, session_cookie, name="Older")
    row = await _get_link(db, older["id"])
    row.created_at = _utcnow() - timedelta(hours=1)
    await db.commit()
    newer = await _create_link(client, session_cookie, name="Newer")

    resp = await client.get("/api/onetime-links/", cookies={"session": session_cookie})
    assert [item["id"] for item in resp.json()] == [newer["id"], older["id"]]


# --- Revocation ---


async def test_delete_revokes_link(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    resp = await client.delete(
        f"/api/onetime-links/{data['id']}", cookies={"session": session_cookie}
    )
    assert resp.status_code == 204

    # Soft revoke: the secret still resolves, but to a revoked link.
    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "revoked", "message": onetime.INVALID_LINK_MESSAGE}
    # The row is kept (for invalid-open attribution) and stays listed with revoked_at set.
    row = await _get_link(db, data["id"])
    assert row.revoked_at is not None
    listed = await client.get("/api/onetime-links/", cookies={"session": session_cookie})
    items = listed.json()
    assert [item["id"] for item in items] == [data["id"]]
    assert items[0]["revoked_at"] is not None


async def test_delete_foreign_or_missing_link_404(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    other = User(id=str(uuid.uuid4()), sub="other-sub", email="other@example.com", name="Other")
    db.add(other)
    await db.commit()
    foreign = OneTimeLink(
        user_id=other.id,
        name="Foreign",
        secret_lookup=lookup_hash("foreign-secret"),
        expires_at=_utcnow() + timedelta(hours=1),
    )
    db.add(foreign)
    await db.commit()
    await db.refresh(foreign)

    cookies = {"session": session_cookie}
    resp = await client.delete(f"/api/onetime-links/{foreign.id}", cookies=cookies)
    assert resp.status_code == 404
    resp = await client.delete("/api/onetime-links/nonexistent", cookies=cookies)
    assert resp.status_code == 404
    # The foreign link is untouched (scalar_one raises if it were deleted).
    await _get_link(db, foreign.id)


async def test_delete_requires_manage_permission(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    url = f"/api/onetime-links/{data['id']}"
    assert (await client.delete(url)).status_code == 401
    create_only = await _make_token(client, session_cookie, ["create_onetime_links"])
    assert (await client.delete(url, headers=_bearer(create_only))).status_code == 403
    manage = await _make_token(client, session_cookie, ["manage_onetime_links"])
    assert (await client.delete(url, headers=_bearer(manage))).status_code == 204


# --- Redemption: single use ---


async def test_redemption_single_use(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 200
    assert resp.json() == {"status": "success"}

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "already_used", "message": onetime.INVALID_LINK_MESSAGE}

    row = await _get_link(db, data["id"])
    assert row.redeemed_at is not None
    assert row.clicks_remaining == 0


async def test_concurrent_redemptions_exactly_one_winner(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    responses = await asyncio.gather(*(client.get(f"/l/{secret}") for _ in range(10)))

    statuses = [resp.status_code for resp in responses]
    assert statuses.count(200) == 1
    assert statuses.count(410) == 9
    for resp in responses:
        if resp.status_code == 200:
            assert resp.json() == {"status": "success"}
        else:
            assert resp.json() == {
                "status": "already_used",
                "message": onetime.INVALID_LINK_MESSAGE,
            }


async def test_unknown_secret_404(client: AsyncClient) -> None:
    resp = await client.get("/l/definitely-not-a-real-secret")
    assert resp.status_code == 404
    assert resp.json() == {"status": "not_found"}


# --- Expiry ---


async def test_expired_link_410(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie, expires_in_hours=1)
    row = await _get_link(db, data["id"])
    row.expires_at = _utcnow() - timedelta(seconds=1)
    await db.commit()

    resp = await client.get(f"/l/{_secret(data)}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "expired", "message": onetime.INVALID_LINK_MESSAGE}
    # An expired link is not claimed.
    await db.refresh(row)
    assert row.redeemed_at is None


# --- notify_on_open ---


async def test_notify_on_open_creates_default_notification(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie, name="Doorbell", notify_on_open=True)
    queue = broker.subscribe(test_user.id)
    try:
        resp = await client.get(f"/l/{_secret(data)}")
        assert resp.status_code == 200
        # The creator's live SSE subscribers see the notification too.
        event = queue.get_nowait()
        assert event["event"] == "notification"
    finally:
        broker.unsubscribe(test_user.id, queue)

    notes = await _notifications(db, test_user.id)
    assert len(notes) == 1
    note = notes[0]
    assert note.title == "Link opened: Doorbell"
    assert note.message == 'The link "Doorbell" was opened.'
    assert note.priority == Priority.low
    assert note.source == "onetime-link"
    assert note.status == Status.unread


async def test_notify_on_open_custom_fields_honored(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(
        client,
        session_cookie,
        notify_on_open=True,
        notify_title="Custom title",
        notify_message="Custom body",
        notify_priority="critical",
    )
    assert (await client.get(f"/l/{_secret(data)}")).status_code == 200

    notes = await _notifications(db, test_user.id)
    assert len(notes) == 1
    assert notes[0].title == "Custom title"
    assert notes[0].message == "Custom body"
    assert notes[0].priority == Priority.critical
    assert notes[0].source == "onetime-link"


async def test_notify_off_creates_no_notification(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)  # notify_on_open defaults to False
    assert (await client.get(f"/l/{_secret(data)}")).status_code == 200
    assert await _notifications(db, test_user.id) == []


async def test_second_redemption_does_not_notify_again(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie, notify_on_open=True)
    secret = _secret(data)
    assert (await client.get(f"/l/{secret}")).status_code == 200
    assert (await client.get(f"/l/{secret}")).status_code == 410
    assert len(await _notifications(db, test_user.id)) == 1


async def test_notification_failure_does_not_fail_redemption(
    client: AsyncClient,
    test_user: User,
    session_cookie: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("notify exploded")

    monkeypatch.setattr(onetime, "create_notification_for", boom)
    data = await _create_link(client, session_cookie, notify_on_open=True)
    resp = await client.get(f"/l/{_secret(data)}")
    assert resp.status_code == 200
    assert resp.json() == {"status": "success"}


# --- Content negotiation ---


async def test_html_success_page_hides_link_metadata(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(
        client,
        session_cookie,
        name="SecretName",
        notify_on_open=True,
        notify_message="PrivateBody",
    )
    resp = await client.get(f"/l/{_secret(data)}", headers={"Accept": "text/html"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "Link opened" in resp.text
    for leak in ("SecretName", "PrivateBody", "Test User", "test@example.com", _secret(data)):
        assert leak not in resp.text


async def test_html_already_used_page(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie, name="SecretName")
    secret = _secret(data)
    assert (await client.get(f"/l/{secret}")).status_code == 200
    resp = await client.get(f"/l/{secret}", headers={"Accept": "text/html"})
    assert resp.status_code == 410
    assert resp.headers["content-type"].startswith("text/html")
    assert "Link already used" in resp.text
    assert onetime.INVALID_LINK_MESSAGE in resp.text
    assert "SecretName" not in resp.text
    assert secret not in resp.text


async def test_html_expired_page(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie, name="SecretName")
    row = await _get_link(db, data["id"])
    row.expires_at = _utcnow() - timedelta(seconds=1)
    await db.commit()
    resp = await client.get(f"/l/{_secret(data)}", headers={"Accept": "text/html"})
    assert resp.status_code == 410
    assert "Link expired" in resp.text
    assert onetime.INVALID_LINK_MESSAGE in resp.text
    assert "SecretName" not in resp.text
    assert _secret(data) not in resp.text


async def test_html_not_found_page(client: AsyncClient) -> None:
    resp = await client.get("/l/no-such-secret", headers={"Accept": "text/html"})
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert "Link not found" in resp.text


async def test_json_without_html_accept(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    # httpx sends Accept: */* by default; explicit JSON must behave the same.
    for headers in ({}, {"Accept": "application/json"}):
        secret = _secret(await _create_link(client, session_cookie))
        resp = await client.get(f"/l/{secret}", headers=headers)
        assert resp.headers["content-type"].startswith("application/json")
        assert resp.json() == {"status": "success"}


# --- Rate limiting ---


async def test_rate_limit_after_30_attempts(client: AsyncClient) -> None:
    for _ in range(30):
        assert (await client.get("/l/bogus-secret")).status_code == 404
    resp = await client.get("/l/bogus-secret")
    assert resp.status_code == 429
    assert resp.json() == {"status": "rate_limited"}
    # HTML clients get the generic page, same status.
    resp = await client.get("/l/bogus-secret", headers={"Accept": "text/html"})
    assert resp.status_code == 429
    assert "Too many attempts" in resp.text


async def test_rate_limit_blocks_valid_link_until_window_passes(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    for _ in range(30):
        assert (await client.get("/l/bogus-secret")).status_code == 404

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 429
    row = await _get_link(db, data["id"])
    assert row.redeemed_at is None  # blocked attempts never claim the link

    # Age every recorded attempt out of the 60s sliding window.
    stale = time.monotonic() - onetime._RATE_LIMIT_WINDOW - 1
    for attempts in onetime._redeem_attempts.values():
        for i in range(len(attempts)):
            attempts[i] = stale

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 200
    assert resp.json() == {"status": "success"}
