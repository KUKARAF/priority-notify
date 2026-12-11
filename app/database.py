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
