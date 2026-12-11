import json
from collections.abc import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.models import SCOPE_PERMISSIONS

engine = create_async_engine(get_settings().DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession]:
    async with async_session() as session:
        yield session


async def backfill_token_permissions(conn: AsyncConnection) -> None:
    """Idempotent data migration: legacy tokens (permissions IS NULL) get the granular
    permission list their coarse scope maps to. Runs at startup after create_all, so it
    covers both alembic-managed and fresh databases."""
    for scope, perms in SCOPE_PERMISSIONS.items():
        await conn.execute(
            text(
                "UPDATE client_tokens SET permissions = :perms "
                "WHERE permissions IS NULL AND scope = :scope"
            ),
            {"perms": json.dumps(sorted(p.value for p in perms)), "scope": scope.value},
        )


async def ensure_onetime_link_columns(conn: AsyncConnection) -> None:
    """Idempotent schema fallback for one_time_links: adds the click-balance/description/
    soft-revoke columns if missing (create_all-managed databases that predate them).
    The clicks_remaining backfill runs ONLY when the column was just added, so live
    balances are never reset on later startups. Mirrors alembic revision c7e2a9d4f6b1."""
    result = await conn.execute(text("PRAGMA table_info(one_time_links)"))
    existing = {row[1] for row in result}
    if "description" not in existing:
        await conn.execute(text("ALTER TABLE one_time_links ADD COLUMN description VARCHAR(500)"))
    added_clicks_remaining = "clicks_remaining" not in existing
    if added_clicks_remaining:
        await conn.execute(
            text(
                "ALTER TABLE one_time_links ADD COLUMN clicks_remaining INTEGER NOT NULL DEFAULT 1"
            )
        )
    if "revoked_at" not in existing:
        await conn.execute(text("ALTER TABLE one_time_links ADD COLUMN revoked_at DATETIME"))
    if added_clicks_remaining:
        await conn.execute(
            text(
                "UPDATE one_time_links SET clicks_remaining = "
                "CASE WHEN redeemed_at IS NULL THEN 1 ELSE 0 END"
            )
        )
