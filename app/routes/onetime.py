"""One-time secret links: create/list/top-up/revoke (authenticated) and redemption
(GET /l/{secret}).

Redemption is unauthenticated — the secret in the URL is the only credential. See
DESIGN_onetime.md for the claim/rate-limit/content-negotiation contract.
"""

import asyncio
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import analytics
from app.auth import generate_api_token, lookup_hash, require_scope
from app.config import Settings, get_settings
from app.database import get_db
from app.models import OneTimeLink, Permission, User
from app.routes.notifications import create_notification_for
from app.schemas import (
    NotificationCreate,
    OneTimeLinkCreate,
    OneTimeLinkCreatedResponse,
    OneTimeLinkResponse,
    OneTimeLinkTopUp,
)

if TYPE_CHECKING:
    from typing import Any

    from sqlalchemy.engine import CursorResult

log = structlog.get_logger()
router = APIRouter(prefix="/api/onetime-links", tags=["onetime-links"])
redeem_router = APIRouter(tags=["onetime-links"])
templates = Jinja2Templates(directory="app/templates")

# Per-IP sliding-window rate limit for redemption attempts (in-memory, per process).
_RATE_LIMIT_WINDOW = 60.0
_RATE_LIMIT_MAX = 30
_redeem_attempts: dict[str, deque[float]] = {}
_last_sweep = 0.0

_STATE_STATUS: dict[str, int] = {
    "success": 200,
    "already_used": 410,
    "expired": 410,
    "revoked": 410,
    "not_found": 404,
    "rate_limited": 429,
}

# Shared sentence for the three invalid states (revoked/already_used/expired); the same
# text is hardcoded in templates/onetime_result.html.
INVALID_LINK_MESSAGE = "This link is not valid anymore. Please reach out to Rafa by other means."
_INVALID_STATES = frozenset({"revoked", "already_used", "expired"})

# Strong refs to fire-and-forget analytics tasks so they aren't GC'd mid-flight.
_analytics_tasks: set[asyncio.Task[None]] = set()
# Global cap on pending analytics sends: the per-IP limiter is bypassable by source-IP
# rotation, so bound outbound amplification process-wide (structlog stays the source of
# truth; dropped sends only lose the Umami copy). See SECURITY_REVIEW_topup.md M1.
_ANALYTICS_MAX_PENDING = 50


# --- Authenticated CRUD ---


@router.post("/", response_model=OneTimeLinkCreatedResponse, status_code=201)
async def create_onetime_link(
    payload: OneTimeLinkCreate,
    user: User = Depends(require_scope(Permission.create_onetime_links)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> OneTimeLinkCreatedResponse:
    secret = generate_api_token()
    link = OneTimeLink(
        user_id=user.id,
        name=payload.name,
        description=payload.description,
        secret_lookup=lookup_hash(secret),
        notify_on_open=payload.notify_on_open,
        notify_title=payload.notify_title,
        notify_message=payload.notify_message,
        notify_priority=payload.notify_priority,
        # Naive UTC, matching how the SQLite DateTime columns round-trip (see oauth.utcnow).
        expires_at=(
            datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=payload.expires_in_hours)
        ),
    )
    db.add(link)
    await db.commit()
    await db.refresh(link)

    log.info("onetime_link_created", link_id=link.id, user_id=user.id, name=payload.name)

    response = OneTimeLinkResponse.model_validate(link)
    return OneTimeLinkCreatedResponse(
        **response.model_dump(), url=f"{settings.public_url}/l/{secret}"
    )


@router.get("/", response_model=list[OneTimeLinkResponse])
async def list_onetime_links(
    user: User = Depends(require_scope(Permission.manage_onetime_links)),
    db: AsyncSession = Depends(get_db),
) -> list[OneTimeLinkResponse]:
    result = await db.execute(
        select(OneTimeLink)
        .where(OneTimeLink.user_id == user.id)
        .order_by(OneTimeLink.created_at.desc())
    )
    return [OneTimeLinkResponse.model_validate(link) for link in result.scalars().all()]


@router.post("/{link_id}/topup", response_model=OneTimeLinkResponse)
async def topup_onetime_link(
    link_id: str,
    payload: OneTimeLinkTopUp | None = None,
    user: User = Depends(require_scope(Permission.manage_onetime_links)),
    db: AsyncSession = Depends(get_db),
) -> OneTimeLinkResponse:
    """Add clicks to an owned, non-revoked, non-expired link. Exhausted links can be
    topped up (resurrected); revoked/expired links get 410, missing/not-owned get 404."""
    clicks = payload.clicks if payload is not None else 1
    now = datetime.now(UTC).replace(tzinfo=None)
    # Atomic conditional increment: the WHERE clause is the DB-level guard.
    claim = cast(
        "CursorResult[Any]",
        await db.execute(
            update(OneTimeLink)
            .where(
                OneTimeLink.id == link_id,
                OneTimeLink.user_id == user.id,
                OneTimeLink.revoked_at.is_(None),
                OneTimeLink.expires_at > now,
            )
            .values(clicks_remaining=OneTimeLink.clicks_remaining + clicks)
        ),
    )
    await db.commit()

    if claim.rowcount == 0:
        result = await db.execute(
            select(OneTimeLink).where(OneTimeLink.id == link_id, OneTimeLink.user_id == user.id)
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="One-time link not found")
        raise HTTPException(status_code=410, detail="One-time link is revoked or expired")

    # rowcount == 1: re-SELECT the owned row for the updated balance.
    result = await db.execute(
        select(OneTimeLink).where(OneTimeLink.id == link_id, OneTimeLink.user_id == user.id)
    )
    link = result.scalar_one()
    log.info(
        "onetime_link_topped_up",
        link_id=link_id,
        user_id=user.id,
        clicks=clicks,
        clicks_remaining=link.clicks_remaining,
    )
    return OneTimeLinkResponse.model_validate(link)


@router.delete("/{link_id}", status_code=204)
async def revoke_onetime_link(
    link_id: str,
    user: User = Depends(require_scope(Permission.manage_onetime_links)),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft revoke: stamp revoked_at, keep the row for invalid-open attribution.
    Idempotent — an already-revoked owned link stays 204 with revoked_at unchanged."""
    now = datetime.now(UTC).replace(tzinfo=None)
    claim = cast(
        "CursorResult[Any]",
        await db.execute(
            update(OneTimeLink)
            .where(
                OneTimeLink.id == link_id,
                OneTimeLink.user_id == user.id,
                OneTimeLink.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        ),
    )
    await db.commit()
    if claim.rowcount == 0:
        result = await db.execute(
            select(OneTimeLink).where(OneTimeLink.id == link_id, OneTimeLink.user_id == user.id)
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="One-time link not found")
        # Already revoked: idempotent 204, revoked_at left unchanged.
    log.info("onetime_link_revoked", link_id=link_id, user_id=user.id)


# --- Unauthenticated redemption ---


def _is_rate_limited(ip: str) -> bool:
    """Sliding window: at most _RATE_LIMIT_MAX attempts per _RATE_LIMIT_WINDOW seconds."""
    global _last_sweep
    now = time.monotonic()
    # Periodic sweep so rotating source IPs cannot grow the dict without bound
    # (keys for IPs with no attempts in the window are evicted).
    if now - _last_sweep > _RATE_LIMIT_WINDOW:
        _last_sweep = now
        for key in list(_redeem_attempts):
            dq = _redeem_attempts[key]
            while dq and dq[0] <= now - _RATE_LIMIT_WINDOW:
                dq.popleft()
            if not dq:
                del _redeem_attempts[key]
    attempts = _redeem_attempts.setdefault(ip, deque())
    while attempts and attempts[0] <= now - _RATE_LIMIT_WINDOW:
        attempts.popleft()
    if len(attempts) >= _RATE_LIMIT_MAX:
        return True
    attempts.append(now)
    return False


def _redeem_response(request: Request, state: str) -> Response:
    status_code = _STATE_STATUS[state]
    if "text/html" in request.headers.get("accept", ""):
        return templates.TemplateResponse(
            request,
            "onetime_result.html",
            {"state": state},
            status_code=status_code,
        )
    body: dict[str, str] = {"status": state}
    if state in _INVALID_STATES:
        body["message"] = INVALID_LINK_MESSAGE
    return JSONResponse(body, status_code=status_code)


def _record_invalid_open(request: Request, row: OneTimeLink, state: str, ip: str) -> None:
    """Log + fire-and-forget analytics for an invalid open of an existing link.

    Never includes the secret or its hash — the URL sent to analytics is redacted.
    """
    log.warning(
        "onetime_invalid_open",
        link_id=row.id,
        user_id=row.user_id,
        link_name=row.name,
        state=state,
        ip=ip,
    )
    if len(_analytics_tasks) >= _ANALYTICS_MAX_PENDING:
        log.warning("analytics_send_dropped", link_id=row.id, state=state)
        return
    task = asyncio.create_task(
        analytics.track_event(
            "onetime-invalid-open",
            {"state": state, "link_id": row.id, "link_name": row.name},
            url="/l/[redacted]",
            ip=ip,
            user_agent=request.headers.get("user-agent"),
        )
    )
    _analytics_tasks.add(task)
    task.add_done_callback(_analytics_tasks.discard)


async def drain_analytics_tasks(timeout: float = 6.0) -> None:
    """Await pending analytics sends on shutdown so events aren't lost (review L1)."""
    pending = set(_analytics_tasks)
    if pending:
        await asyncio.wait(pending, timeout=timeout)


async def _notify_creator(db: AsyncSession, link: OneTimeLink) -> None:
    """Best-effort open notification; a failure here must never fail the redemption."""
    try:
        result = await db.execute(select(User).where(User.id == link.user_id))
        user = result.scalar_one_or_none()
        if user is None:
            log.warning("onetime_notify_no_creator", link_id=link.id, user_id=link.user_id)
            return
        await create_notification_for(
            db,
            user,
            NotificationCreate(
                title=link.notify_title or f"Link opened: {link.name}",
                message=link.notify_message
                or link.description
                or f'The link "{link.name}" was opened.',
                priority=link.notify_priority,
                source="onetime-link",
            ),
        )
    except Exception:
        log.warning("onetime_notify_failed", link_id=link.id, user_id=link.user_id, exc_info=True)


@redeem_router.get("/l/{secret}")
async def redeem_onetime_link(
    secret: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    ip = request.client.host if request.client is not None else "unknown"
    if _is_rate_limited(ip):
        log.warning("onetime_redeem_rate_limited", ip=ip)
        return _redeem_response(request, "rate_limited")

    lookup = lookup_hash(secret)
    now = datetime.now(UTC).replace(tzinfo=None)
    # Atomic claim: the conditional UPDATE is the DB-level guard, so concurrent GETs
    # can never over-redeem the click balance (rowcount == 1 wins).
    claim = cast(
        "CursorResult[Any]",
        await db.execute(
            update(OneTimeLink)
            .where(
                OneTimeLink.secret_lookup == lookup,
                OneTimeLink.clicks_remaining > 0,
                OneTimeLink.revoked_at.is_(None),
                OneTimeLink.expires_at > now,
            )
            .values(clicks_remaining=OneTimeLink.clicks_remaining - 1, redeemed_at=now)
        ),
    )
    await db.commit()

    if claim.rowcount == 1:
        result = await db.execute(select(OneTimeLink).where(OneTimeLink.secret_lookup == lookup))
        row = result.scalar_one_or_none()
        if row is not None and secrets.compare_digest(row.secret_lookup, lookup):
            log.info("onetime_link_redeemed", link_id=row.id, user_id=row.user_id)
            if row.notify_on_open:
                await _notify_creator(db, row)
        return _redeem_response(request, "success")

    result = await db.execute(select(OneTimeLink).where(OneTimeLink.secret_lookup == lookup))
    row = result.scalar_one_or_none()
    if row is None:
        return _redeem_response(request, "not_found")
    if row.revoked_at is not None:
        state = "revoked"
    elif row.clicks_remaining == 0:
        state = "already_used"
    else:
        state = "expired"
    _record_invalid_open(request, row, state, ip)
    return _redeem_response(request, state)
