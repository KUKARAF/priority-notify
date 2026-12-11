"""One-time links extension (DESIGN_onetime.md §6): click balances, top-ups, descriptions,
soft revoke, invalid-open classification + analytics wiring, and HTML result pages."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app import analytics
from app.auth import lookup_hash
from app.models import OneTimeLink, User
from app.routes import onetime
from tests.test_onetime import (
    INSUFFICIENT,
    _bearer,
    _create_link,
    _get_link,
    _make_token,
    _notifications,
    _secret,
    _utcnow,
)

# --- Top-ups ---


async def test_topup_default_no_body(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    assert data["clicks_remaining"] == 1
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup", cookies={"session": session_cookie}
    )
    assert resp.status_code == 200
    assert resp.json()["clicks_remaining"] == 2


async def test_topup_empty_body_defaults_to_one(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup", json={}, cookies={"session": session_cookie}
    )
    assert resp.status_code == 200
    assert resp.json()["clicks_remaining"] == 2


async def test_topup_custom_clicks(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup",
        json={"clicks": 3},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 200
    assert resp.json()["clicks_remaining"] == 4


@pytest.mark.parametrize("clicks", [0, 101, -1])
async def test_topup_clicks_validation(
    client: AsyncClient, test_user: User, session_cookie: str, clicks: int
) -> None:
    data = await _create_link(client, session_cookie)
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup",
        json={"clicks": clicks},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("clicks", [1, 100])
async def test_topup_clicks_bounds_accepted(
    client: AsyncClient, test_user: User, session_cookie: str, clicks: int
) -> None:
    data = await _create_link(client, session_cookie)
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup",
        json={"clicks": clicks},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 200
    assert resp.json()["clicks_remaining"] == 1 + clicks


async def test_topup_requires_manage_permission(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    url = f"/api/onetime-links/{data['id']}/topup"
    assert (await client.post(url)).status_code == 401
    for perms in ([], ["read_notifications"], ["write_notifications"], ["create_onetime_links"]):
        token = await _make_token(client, session_cookie, perms)
        resp = await client.post(url, headers=_bearer(token))
        assert resp.status_code == 403
        assert resp.json()["detail"] == INSUFFICIENT
    manage = await _make_token(client, session_cookie, ["manage_onetime_links"])
    assert (await client.post(url, headers=_bearer(manage))).status_code == 200


async def test_topup_foreign_or_missing_link_404(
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
    resp = await client.post(f"/api/onetime-links/{foreign.id}/topup", cookies=cookies)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "One-time link not found"
    resp = await client.post("/api/onetime-links/nonexistent/topup", cookies=cookies)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "One-time link not found"
    # The foreign link is untouched.
    await db.refresh(foreign)
    assert foreign.clicks_remaining == 1


async def test_topup_revoked_link_410(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    cookies = {"session": session_cookie}
    resp = await client.delete(f"/api/onetime-links/{data['id']}", cookies=cookies)
    assert resp.status_code == 204
    resp = await client.post(f"/api/onetime-links/{data['id']}/topup", cookies=cookies)
    assert resp.status_code == 410
    assert resp.json()["detail"] == "One-time link is revoked or expired"


async def test_topup_expired_link_410(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    row = await _get_link(db, data["id"])
    row.expires_at = _utcnow() - timedelta(seconds=1)
    await db.commit()
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup", cookies={"session": session_cookie}
    )
    assert resp.status_code == 410
    assert resp.json()["detail"] == "One-time link is revoked or expired"


async def test_topup_resurrects_exhausted_link(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    cookies = {"session": session_cookie}
    assert (await client.get(f"/l/{secret}")).status_code == 200
    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 410
    assert resp.json()["status"] == "already_used"

    resp = await client.post(f"/api/onetime-links/{data['id']}/topup", cookies=cookies)
    assert resp.status_code == 200
    assert resp.json()["clicks_remaining"] == 1
    assert (await client.get(f"/l/{secret}")).status_code == 200


async def test_topup_response_round_trip(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(
        client,
        session_cookie,
        name="Round trip",
        description="A description",
        notify_on_open=True,
        notify_title="Title",
        notify_message="Body",
        notify_priority="high",
    )
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup",
        json={"clicks": 2},
        cookies={"session": session_cookie},
    )
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["clicks_remaining"] == 3
    for field in (
        "id",
        "name",
        "description",
        "notify_on_open",
        "notify_title",
        "notify_message",
        "notify_priority",
        "created_at",
        "expires_at",
        "redeemed_at",
        "revoked_at",
    ):
        assert updated[field] == data[field]
    assert "url" not in updated
    # The list endpoint reflects the new balance too.
    listed = await client.get("/api/onetime-links/", cookies={"session": session_cookie})
    assert listed.json()[0]["clicks_remaining"] == 3


# --- Redemption balance ---


async def test_balance_two_redemptions_then_exhausted(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    cookies = {"session": session_cookie}
    resp = await client.post(f"/api/onetime-links/{data['id']}/topup", cookies=cookies)
    assert resp.json()["clicks_remaining"] == 2

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 200
    assert resp.json() == {"status": "success"}
    row = await _get_link(db, data["id"])
    first_redeemed_at = row.redeemed_at
    assert first_redeemed_at is not None
    assert row.clicks_remaining == 1

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 200
    await db.refresh(row)
    assert row.redeemed_at is not None
    assert row.redeemed_at >= first_redeemed_at  # last successful redemption
    assert row.clicks_remaining == 0

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "already_used", "message": onetime.INVALID_LINK_MESSAGE}
    # Exhausted rows are kept, never deleted.
    row = await _get_link(db, data["id"])
    assert row.clicks_remaining == 0


async def test_concurrent_redemptions_balance_two_exactly_two_winners(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup", cookies={"session": session_cookie}
    )
    assert resp.json()["clicks_remaining"] == 2

    responses = await asyncio.gather(*(client.get(f"/l/{secret}") for _ in range(5)))
    statuses = [resp.status_code for resp in responses]
    assert statuses.count(200) == 2
    assert statuses.count(410) == 3
    for resp in responses:
        if resp.status_code == 200:
            assert resp.json() == {"status": "success"}
        else:
            assert resp.json() == {
                "status": "already_used",
                "message": onetime.INVALID_LINK_MESSAGE,
            }
    row = await _get_link(db, data["id"])
    assert row.clicks_remaining == 0


async def test_concurrent_topups_and_redemptions_never_negative(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    cookies = {"session": session_cookie}
    topup_url = f"/api/onetime-links/{data['id']}/topup"

    async def topup() -> Any:
        return await client.post(topup_url, cookies=cookies)

    async def redeem() -> Any:
        return await client.get(f"/l/{secret}")

    results = await asyncio.gather(*(topup() for _ in range(3)), *(redeem() for _ in range(6)))
    topups, redeems = results[:3], results[3:]
    # The link is live throughout, so every topup succeeds (+1 each).
    assert all(resp.status_code == 200 for resp in topups)
    successes = sum(resp.status_code == 200 for resp in redeems)
    for resp in redeems:
        assert resp.status_code in (200, 410)
        if resp.status_code == 410:
            # A loser whose claim failed at balance 0 can classify as 'expired' if a
            # concurrent topup refilled the balance before its classification SELECT
            # (§6.2 priority order). Both are invalid states with the shared message.
            body = resp.json()
            assert body["status"] in ("already_used", "expired")
            assert body["message"] == onetime.INVALID_LINK_MESSAGE
    assert successes <= 4  # 1 initial click + 3 topups
    row = await _get_link(db, data["id"])
    assert row.clicks_remaining == 1 + 3 - successes
    assert row.clicks_remaining >= 0


# --- Invalid-state classification priority ---


async def test_revoked_redemption_json(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    cookies = {"session": session_cookie}
    resp = await client.delete(f"/api/onetime-links/{data['id']}", cookies=cookies)
    assert resp.status_code == 204
    resp = await client.get(f"/l/{_secret(data)}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "revoked", "message": onetime.INVALID_LINK_MESSAGE}


async def test_revoked_takes_priority_over_exhausted_and_expired(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    secret = _secret(data)
    cookies = {"session": session_cookie}
    assert (await client.get(f"/l/{secret}")).status_code == 200  # exhaust it
    resp = await client.delete(f"/api/onetime-links/{data['id']}", cookies=cookies)
    assert resp.status_code == 204
    row = await _get_link(db, data["id"])
    row.expires_at = _utcnow() - timedelta(seconds=1)
    await db.commit()

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "revoked", "message": onetime.INVALID_LINK_MESSAGE}


async def test_revoked_takes_priority_over_expired(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    cookies = {"session": session_cookie}
    resp = await client.delete(f"/api/onetime-links/{data['id']}", cookies=cookies)
    assert resp.status_code == 204
    row = await _get_link(db, data["id"])
    row.expires_at = _utcnow() - timedelta(seconds=1)
    await db.commit()

    resp = await client.get(f"/l/{_secret(data)}")
    assert resp.status_code == 410
    assert resp.json()["status"] == "revoked"


async def test_expired_with_balance_remaining_is_expired_not_used(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    resp = await client.post(
        f"/api/onetime-links/{data['id']}/topup",
        json={"clicks": 2},
        cookies={"session": session_cookie},
    )
    assert resp.json()["clicks_remaining"] == 3
    row = await _get_link(db, data["id"])
    row.expires_at = _utcnow() - timedelta(seconds=1)
    await db.commit()

    resp = await client.get(f"/l/{_secret(data)}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "expired", "message": onetime.INVALID_LINK_MESSAGE}


# --- Invalid-open analytics wiring ---


class _TrackSpy:
    """Async stand-in for app.analytics.track_event recording every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))


async def _make_invalid_link(
    client: AsyncClient, session_cookie: str, db: AsyncSession, state: str
) -> dict[str, Any]:
    data = await _create_link(client, session_cookie, name="Analytics link")
    cookies = {"session": session_cookie}
    if state == "revoked":
        assert (
            await client.delete(f"/api/onetime-links/{data['id']}", cookies=cookies)
        ).status_code == 204
    elif state == "already_used":
        assert (await client.get(f"/l/{_secret(data)}")).status_code == 200
    elif state == "expired":
        row = await _get_link(db, data["id"])
        row.expires_at = _utcnow() - timedelta(seconds=1)
        await db.commit()
    else:
        raise ValueError(state)
    return data


@pytest.mark.parametrize("state", ["revoked", "already_used", "expired"])
async def test_invalid_open_fires_analytics_once_redacted(
    client: AsyncClient,
    test_user: User,
    session_cookie: str,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    data = await _make_invalid_link(client, session_cookie, db, state)
    secret = _secret(data)
    spy = _TrackSpy()
    monkeypatch.setattr(analytics, "track_event", spy)

    resp = await client.get(f"/l/{secret}")
    assert resp.status_code == 410
    assert resp.json() == {"status": state, "message": onetime.INVALID_LINK_MESSAGE}
    # Fire-and-forget task: let the loop run it before asserting.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert len(spy.calls) == 1
    args, kwargs = spy.calls[0]
    assert args[0] == "onetime-invalid-open"
    assert args[1] == {"state": state, "link_id": data["id"], "link_name": data["name"]}
    assert kwargs["url"] == "/l/[redacted]"
    assert kwargs["ip"] == "127.0.0.1"  # ASGITransport's default client address
    assert "user_agent" in kwargs
    # No secret material anywhere in the call.
    blob = repr(spy.calls)
    assert secret not in blob
    assert lookup_hash(secret) not in blob


async def test_analytics_failure_does_not_break_invalid_response(
    client: AsyncClient,
    test_user: User,
    session_cookie: str,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await _make_invalid_link(client, session_cookie, db, "revoked")

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("analytics exploded")

    monkeypatch.setattr(analytics, "track_event", boom)
    resp = await client.get(f"/l/{_secret(data)}")
    assert resp.status_code == 410
    assert resp.json() == {"status": "revoked", "message": onetime.INVALID_LINK_MESSAGE}
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_success_not_found_rate_limited_fire_no_analytics(
    client: AsyncClient,
    test_user: User,
    session_cookie: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = _TrackSpy()
    monkeypatch.setattr(analytics, "track_event", spy)

    data = await _create_link(client, session_cookie)
    assert (await client.get(f"/l/{_secret(data)}")).status_code == 200
    await asyncio.sleep(0)
    assert spy.calls == []

    assert (await client.get("/l/definitely-not-a-real-secret")).status_code == 404
    await asyncio.sleep(0)
    assert spy.calls == []

    # Trip the per-IP rate limit, then open a valid link while limited.
    for _ in range(30):
        await client.get("/l/bogus-secret")
    fresh = await _create_link(client, session_cookie)
    resp = await client.get(f"/l/{_secret(fresh)}")
    assert resp.status_code == 429
    assert resp.json() == {"status": "rate_limited"}
    await asyncio.sleep(0)
    assert spy.calls == []


async def test_invalid_open_structlog_warning_fields(
    client: AsyncClient,
    test_user: User,
    session_cookie: str,
    db: AsyncSession,
) -> None:
    data = await _make_invalid_link(client, session_cookie, db, "revoked")
    secret = _secret(data)
    with capture_logs() as logs:
        resp = await client.get(f"/l/{secret}")
        await asyncio.sleep(0)
    assert resp.status_code == 410

    events = [entry for entry in logs if entry["event"] == "onetime_invalid_open"]
    assert len(events) == 1
    entry = events[0]
    assert entry["log_level"] == "warning"
    assert entry["link_id"] == data["id"]
    assert entry["user_id"] == test_user.id
    assert entry["link_name"] == data["name"]
    assert entry["state"] == "revoked"
    assert entry["ip"] == "127.0.0.1"
    blob = repr(logs)
    assert secret not in blob
    assert lookup_hash(secret) not in blob


# --- Description ---


async def test_description_optional_defaults_none(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie)
    assert data["description"] is None
    assert data["clicks_remaining"] == 1
    assert data["revoked_at"] is None


async def test_description_round_trips_create_and_list(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    data = await _create_link(client, session_cookie, description="Gate code hint")
    assert data["description"] == "Gate code hint"
    listed = await client.get("/api/onetime-links/", cookies={"session": session_cookie})
    assert listed.json()[0]["description"] == "Gate code hint"


async def test_description_length_validation(
    client: AsyncClient, test_user: User, session_cookie: str
) -> None:
    cookies = {"session": session_cookie}
    resp = await client.post(
        "/api/onetime-links/", json={"name": "x", "description": "d" * 501}, cookies=cookies
    )
    assert resp.status_code == 422
    resp = await client.post(
        "/api/onetime-links/", json={"name": "x", "description": "d" * 500}, cookies=cookies
    )
    assert resp.status_code == 201
    assert resp.json()["description"] == "d" * 500


async def test_description_used_as_notify_message_when_unset(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(
        client, session_cookie, notify_on_open=True, description="Description body"
    )
    assert (await client.get(f"/l/{_secret(data)}")).status_code == 200
    notes = await _notifications(db, test_user.id)
    assert len(notes) == 1
    assert notes[0].message == "Description body"


async def test_notify_message_wins_over_description(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(
        client,
        session_cookie,
        notify_on_open=True,
        description="Description body",
        notify_message="Explicit body",
    )
    assert (await client.get(f"/l/{_secret(data)}")).status_code == 200
    notes = await _notifications(db, test_user.id)
    assert len(notes) == 1
    assert notes[0].message == "Explicit body"


async def test_create_ignores_initial_click_count_fields(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    # OneTimeLinkCreate accepts no initial click count; extra fields are ignored.
    data = await _create_link(client, session_cookie, clicks_remaining=5, clicks=5)
    assert data["clicks_remaining"] == 1
    row = await _get_link(db, data["id"])
    assert row.clicks_remaining == 1


# --- Soft revoke ---


async def test_soft_revoke_idempotent_keeps_row_and_timestamp(
    client: AsyncClient, test_user: User, session_cookie: str, db: AsyncSession
) -> None:
    data = await _create_link(client, session_cookie)
    cookies = {"session": session_cookie}
    url = f"/api/onetime-links/{data['id']}"
    assert (await client.delete(url, cookies=cookies)).status_code == 204
    row = await _get_link(db, data["id"])
    first_revoked_at = row.revoked_at
    assert first_revoked_at is not None

    # Second DELETE: idempotent 204, revoked_at unchanged.
    assert (await client.delete(url, cookies=cookies)).status_code == 204
    await db.refresh(row)
    assert row.revoked_at == first_revoked_at

    # Row kept and listed as revoked.
    listed = await client.get("/api/onetime-links/", cookies=cookies)
    items = listed.json()
    assert [item["id"] for item in items] == [data["id"]]
    assert items[0]["revoked_at"] is not None


# --- HTML invalid pages ---


@pytest.mark.parametrize(
    ("state", "heading"),
    [
        ("revoked", "Link revoked"),
        ("already_used", "Link already used"),
        ("expired", "Link expired"),
    ],
)
async def test_html_invalid_pages_share_sentence_and_hide_metadata(
    client: AsyncClient,
    test_user: User,
    session_cookie: str,
    db: AsyncSession,
    state: str,
    heading: str,
) -> None:
    data = await _create_link(
        client, session_cookie, name="SecretName", description="PrivateDescription"
    )
    secret = _secret(data)
    cookies = {"session": session_cookie}
    if state == "revoked":
        assert (
            await client.delete(f"/api/onetime-links/{data['id']}", cookies=cookies)
        ).status_code == 204
    elif state == "already_used":
        assert (await client.get(f"/l/{secret}")).status_code == 200
    else:
        row = await _get_link(db, data["id"])
        row.expires_at = _utcnow() - timedelta(seconds=1)
        await db.commit()

    resp = await client.get(f"/l/{secret}", headers={"Accept": "text/html"})
    assert resp.status_code == 410
    assert resp.headers["content-type"].startswith("text/html")
    assert heading in resp.text
    assert onetime.INVALID_LINK_MESSAGE in resp.text
    for leak in ("SecretName", "PrivateDescription", "Test User", "test@example.com", secret):
        assert leak not in resp.text
