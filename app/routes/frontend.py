from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user_from_session
from app.config import Settings, get_settings
from app.database import get_db
from app.models import (
    PERMISSION_LABELS,
    ClientToken,
    ManagementKey,
    Notification,
    OAuthGrant,
    OneTimeLink,
    Priority,
    Status,
    User,
)
from app.oauth import resource_url
from app.schemas import ManagementKeyStatus

router = APIRouter(tags=["frontend"])
templates = Jinja2Templates(directory="app/templates")


async def _get_optional_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User | None:
    return await get_current_user_from_session(request, db, settings)


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    status: str | None = None,
    priority: str | None = None,
    user: User | None = Depends(_get_optional_user),
) -> HTMLResponse:
    if not user:
        return templates.TemplateResponse(request, "login.html")

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "filter_status": status,
            "filter_priority": priority,
            "active": "dashboard",
        },
    )


@router.get("/notifications/fragment", response_class=HTMLResponse)
async def notifications_fragment(
    request: Request,
    status: str | None = None,
    priority: str | None = None,
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(_get_optional_user),
) -> HTMLResponse:
    if not user:
        return HTMLResponse("", status_code=200)

    query = select(Notification).where(Notification.user_id == user.id)
    count_query = (
        select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
    )

    if status:
        query = query.where(Notification.status == Status(status))
        count_query = count_query.where(Notification.status == Status(status))
    if priority:
        query = query.where(Notification.priority == Priority(priority))
        count_query = count_query.where(Notification.priority == Priority(priority))

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    query = query.order_by(Notification.created_at.desc()).offset(offset).limit(limit)
    result = await db.execute(query)
    notifications = result.scalars().all()

    has_more = (offset + limit) < total
    next_offset = offset + limit

    return templates.TemplateResponse(
        request,
        "notification_fragment.html",
        {
            "notifications": notifications,
            "has_more": has_more,
            "next_offset": next_offset,
            "limit": limit,
            "filter_status": status,
            "filter_priority": priority,
        },
    )


@router.get("/tokens", response_class=HTMLResponse)
async def tokens_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User | None = Depends(_get_optional_user),
) -> HTMLResponse:
    if not user:
        return RedirectResponse("/auth/login")  # type: ignore[return-value]

    result = await db.execute(
        select(ClientToken)
        .where(ClientToken.user_id == user.id)
        .order_by(ClientToken.created_at.desc())
    )
    tokens = result.scalars().all()

    mk_result = await db.execute(select(ManagementKey).where(ManagementKey.user_id == user.id))
    mk = mk_result.scalar_one_or_none()
    mgmt_key = (
        ManagementKeyStatus(exists=False)
        if mk is None
        else ManagementKeyStatus(
            exists=True, created_at=mk.created_at, last_used_at=mk.last_used_at
        )
    )

    grants_result = await db.execute(
        select(OAuthGrant)
        .where(OAuthGrant.user_id == user.id)
        .order_by(OAuthGrant.created_at.desc())
    )

    links_result = await db.execute(
        select(OneTimeLink)
        .where(OneTimeLink.user_id == user.id)
        .order_by(OneTimeLink.created_at.desc())
    )

    return templates.TemplateResponse(
        request,
        "tokens.html",
        {
            "user": user,
            "tokens": tokens,
            "mgmt_key": mgmt_key,
            "grants": grants_result.scalars().all(),
            "links": links_result.scalars().all(),
            "permission_options": [
                {"value": p.value, "label": label} for p, label in PERMISSION_LABELS.items()
            ],
            # Naive UTC to match how timestamps are stored (see DESIGN_onetime.md).
            "now": datetime.now(UTC).replace(tzinfo=None),
            "mcp_url": resource_url(settings) if settings.MCP_ENABLED else None,
            "active": "tokens",
        },
    )
