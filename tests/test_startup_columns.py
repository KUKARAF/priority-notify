"""Startup schema fallback (DESIGN_onetime.md §6.5): ensure_onetime_link_columns adds the
extension columns to pre-extension databases, backfills clicks_remaining exactly once,
and never resets live balances on later startups."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.database import ensure_onetime_link_columns
from app.models import Base

# Pre-extension one_time_links schema, types copied from alembic revision a9c3e7f1b2d4
# (sa.Enum(...) materializes as VARCHAR(8); created_at server_default now()).
_PRE_EXTENSION_DDL = """
CREATE TABLE one_time_links (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    name VARCHAR(255) NOT NULL,
    secret_lookup VARCHAR(64) NOT NULL,
    notify_on_open BOOLEAN NOT NULL,
    notify_title VARCHAR(500),
    notify_message TEXT,
    notify_priority VARCHAR(8) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at DATETIME NOT NULL,
    redeemed_at DATETIME,
    PRIMARY KEY (id),
    FOREIGN KEY(user_id) REFERENCES users (id)
)
"""


def _dt(**offset: float) -> str:
    return (datetime.now(UTC).replace(tzinfo=None) + timedelta(**offset)).isoformat(sep=" ")


async def _insert_legacy_row(
    conn: AsyncConnection, link_id: str, *, redeemed_at: str | None
) -> None:
    await conn.execute(
        text(
            "INSERT INTO one_time_links"
            " (id, user_id, name, secret_lookup, notify_on_open, notify_priority,"
            "  expires_at, redeemed_at)"
            " VALUES (:id, 'user-1', :name, :lookup, 0, 'low', :expires, :redeemed)"
        ),
        {
            "id": link_id,
            "name": f"legacy-{link_id}",
            "lookup": f"lookup-{link_id}",
            "expires": _dt(hours=1),
            "redeemed": redeemed_at,
        },
    )


async def _columns(conn: AsyncConnection) -> set[str]:
    result = await conn.execute(text("PRAGMA table_info(one_time_links)"))
    return {row[1] for row in result}


async def _balance(conn: AsyncConnection, link_id: str) -> int:
    result = await conn.execute(
        text("SELECT clicks_remaining FROM one_time_links WHERE id = :id"), {"id": link_id}
    )
    return result.scalar_one()


async def test_adds_missing_columns_and_backfills_once() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(_PRE_EXTENSION_DDL))
            await _insert_legacy_row(conn, "redeemed", redeemed_at=_dt(hours=-1))
            await _insert_legacy_row(conn, "unredeemed", redeemed_at=None)

            await ensure_onetime_link_columns(conn)

            assert {"description", "clicks_remaining", "revoked_at"} <= await _columns(conn)
            # Backfill: already-redeemed legacy links stay exhausted, others get 1 click.
            assert await _balance(conn, "redeemed") == 0
            assert await _balance(conn, "unredeemed") == 1
            result = await conn.execute(text("SELECT description, revoked_at FROM one_time_links"))
            assert all(row[0] is None and row[1] is None for row in result)
    finally:
        await engine.dispose()


async def test_second_run_preserves_live_balances() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(_PRE_EXTENSION_DDL))
            await _insert_legacy_row(conn, "redeemed", redeemed_at=_dt(hours=-1))
            await _insert_legacy_row(conn, "unredeemed", redeemed_at=None)
            await ensure_onetime_link_columns(conn)

            # Simulate live usage after the first startup.
            await conn.execute(
                text("UPDATE one_time_links SET clicks_remaining = 5 WHERE id = 'unredeemed'")
            )
            await ensure_onetime_link_columns(conn)

            assert await _balance(conn, "unredeemed") == 5
            assert await _balance(conn, "redeemed") == 0
    finally:
        await engine.dispose()


async def test_noop_on_fresh_create_all_database() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    "INSERT INTO one_time_links"
                    " (id, user_id, name, secret_lookup, notify_on_open, notify_priority,"
                    "  expires_at, clicks_remaining)"
                    " VALUES ('live', 'user-1', 'live', 'lookup-live', 0, 'low', :expires, 7)"
                ),
                {"expires": _dt(hours=1)},
            )

            await ensure_onetime_link_columns(conn)

            assert {"description", "clicks_remaining", "revoked_at"} <= await _columns(conn)
            assert await _balance(conn, "live") == 7
    finally:
        await engine.dispose()
