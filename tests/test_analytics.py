"""Module-level tests for app.analytics (DESIGN_onetime.md §6.4).

Route wiring tests (invalid-open events fired from redemption) belong to workstream D.
The autouse ``disable_analytics`` fixture keeps UMAMI_ENABLED=false by default; tests
that exercise sending re-enable it explicitly and spy on httpx instead of the network.
"""

import json
import secrets
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from app import analytics
from app.auth import lookup_hash
from app.config import get_settings

EVENT_NAME = "onetime-invalid-open"
EVENT_DATA: dict[str, str | int] = {
    "state": "revoked",
    "link_id": "link-123",
    "link_name": "Test link",
}
REDACTED_URL = "/l/[redacted]"
TEST_IP = "203.0.113.7"
TEST_UA = "Mozilla/5.0 (analytics-test)"


class _Spy:
    """Captures AsyncClient construction and post() calls; can simulate failures."""

    def __init__(self, *, status: int = 200, exc: Exception | None = None) -> None:
        self.client_kwargs: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []
        self.status = status
        self.exc = exc

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spy = self

        class SpyClient:
            def __init__(self, **kwargs: Any) -> None:
                spy.client_kwargs.append(kwargs)

            async def __aenter__(self) -> "SpyClient":
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, url: str, **kwargs: Any) -> httpx.Response:
                spy.posts.append({"url": url, **kwargs})
                if spy.exc is not None:
                    raise spy.exc
                return httpx.Response(spy.status, request=httpx.Request("POST", url))

        monkeypatch.setattr(httpx, "AsyncClient", SpyClient)


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UMAMI_ENABLED", "true")
    get_settings.cache_clear()


def _forbid_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("httpx.AsyncClient must not be constructed")

    monkeypatch.setattr(httpx, "AsyncClient", boom)


async def test_disabled_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # UMAMI_ENABLED=false is the autouse default.
    _forbid_http(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)


async def test_empty_website_id_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setenv("UMAMI_WEBSITE_ID", "")
    get_settings.cache_clear()
    _forbid_http(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)


async def test_enabled_sends_event(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    spy = _Spy()
    spy.install(monkeypatch)
    await analytics.track_event(
        EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP, user_agent=TEST_UA
    )

    settings = get_settings()
    assert spy.client_kwargs == [{"timeout": 5}]
    assert len(spy.posts) == 1
    post = spy.posts[0]
    assert post["url"] == f"{settings.UMAMI_URL.rstrip('/')}/api/send"
    assert post["url"].endswith("/api/send")

    body = post["json"]
    assert body["type"] == "event"
    payload = body["payload"]
    assert payload["website"] == settings.UMAMI_WEBSITE_ID
    assert payload["hostname"] == urlparse(settings.public_url).hostname
    assert payload["url"] == REDACTED_URL
    assert payload["name"] == EVENT_NAME
    assert payload["data"] == EVENT_DATA
    assert payload["screen"] == "1920x1080"
    assert payload["language"] == "en-US"

    headers = post["headers"]
    assert headers["User-Agent"] == TEST_UA
    assert not any(key.lower() == "x-forwarded-for" for key in headers)
    # The client IP is for failure logging only — it must never reach Umami.
    assert TEST_IP not in json.dumps(body)


async def test_enabled_without_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    spy = _Spy()
    spy.install(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=None)

    assert len(spy.posts) == 1
    headers = spy.posts[0]["headers"]
    assert "User-Agent" not in headers
    assert not any(key.lower() == "x-forwarded-for" for key in headers)


async def test_transport_failure_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    spy = _Spy(exc=httpx.ConnectError("connection refused"))
    spy.install(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)
    assert len(spy.posts) == 1  # attempted, failed, swallowed


async def test_non_2xx_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    spy = _Spy(status=500)
    spy.install(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)
    assert len(spy.posts) == 1


async def test_payload_carries_no_secret_material(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    spy = _Spy()
    spy.install(monkeypatch)
    secret = secrets.token_urlsafe(32)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)

    body_text = json.dumps(spy.posts[0]["json"])
    assert secret not in body_text
    assert lookup_hash(secret) not in body_text
    payload = spy.posts[0]["json"]["payload"]
    assert payload["url"] == REDACTED_URL
    assert set(payload["data"]) == {"state", "link_id", "link_name"}


async def test_settings_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # Disabled first (autouse default): nothing sent.
    _forbid_http(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)
    # Re-enabled mid-test: the next call picks up the new settings.
    _enable(monkeypatch)
    spy = _Spy()
    spy.install(monkeypatch)
    await analytics.track_event(EVENT_NAME, EVENT_DATA, url=REDACTED_URL, ip=TEST_IP)
    assert len(spy.posts) == 1


# --- Global pending-send cap and shutdown drain (SECURITY_REVIEW_topup.md M1/L1) ---


async def test_pending_cap_drops_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """At the pending cap, invalid opens still log but spawn no analytics task."""
    import asyncio

    from app.routes import onetime

    started = 0

    async def slow_track(*args: Any, **kwargs: Any) -> None:
        nonlocal started
        started += 1
        await asyncio.sleep(0.05)

    monkeypatch.setattr(onetime.analytics, "track_event", slow_track)

    class Req:
        headers = {"user-agent": TEST_UA}

    class Row:
        id = "link-cap"
        user_id = "user-1"
        name = "Cap test"

    for _ in range(onetime._ANALYTICS_MAX_PENDING + 5):
        onetime._record_invalid_open(Req(), Row(), "revoked", TEST_IP)  # type: ignore[arg-type]
    assert len(onetime._analytics_tasks) == onetime._ANALYTICS_MAX_PENDING
    await onetime.drain_analytics_tasks(timeout=5)
    assert started == onetime._ANALYTICS_MAX_PENDING
    assert not onetime._analytics_tasks


async def test_drain_awaits_pending_tasks() -> None:
    import asyncio

    from app.routes import onetime

    done = False

    async def slow() -> None:
        nonlocal done
        await asyncio.sleep(0.05)
        done = True

    task = asyncio.create_task(slow())
    onetime._analytics_tasks.add(task)
    task.add_done_callback(onetime._analytics_tasks.discard)
    await onetime.drain_analytics_tasks(timeout=5)
    assert done
    assert not onetime._analytics_tasks
