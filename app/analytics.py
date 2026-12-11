"""Fire-and-forget Umami analytics for invalid one-time-link opens (DESIGN_onetime.md §6.4).

Never sends secrets or client IPs to Umami; every failure is logged and swallowed so
analytics can never raise into (or delay) a redemption response.
"""

from urllib.parse import urlparse

import httpx
import structlog

from app.config import get_settings

log = structlog.get_logger()


async def track_event(
    name: str,
    data: dict[str, str | int],
    url: str,
    ip: str | None,
    user_agent: str | None = None,
) -> None:
    """Send one event to Umami. Never raises; ``ip`` is for failure logging only."""
    try:
        settings = get_settings()
        if not settings.UMAMI_ENABLED or not settings.UMAMI_WEBSITE_ID:
            return
        headers = {"User-Agent": user_agent} if user_agent else {}
        body = {
            "type": "event",
            "payload": {
                "website": settings.UMAMI_WEBSITE_ID,
                "hostname": urlparse(settings.public_url).hostname,
                "url": url,
                "name": name,
                "data": data,
                "screen": "1920x1080",
                "language": "en-US",
            },
        }
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"{settings.UMAMI_URL.rstrip('/')}/api/send", json=body, headers=headers
            )
        if not response.is_success:
            log.warning("analytics_send_failed", status=response.status_code, ip=ip)
    except Exception as exc:
        log.warning("analytics_send_failed", error=str(exc), ip=ip)
