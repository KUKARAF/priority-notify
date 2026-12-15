from collections import Counter

import structlog
from fastapi import APIRouter, Depends
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_scope
from app.database import get_db
from app.models import Permission, UrgentProduct, User
from app.schemas import (
    UrgentCategory,
    UrgentProductMark,
    UrgentProductResponse,
    UrgentProductsResponse,
)

log = structlog.get_logger()
router = APIRouter(prefix="/api/produce", tags=["produce"])


@router.get("/urgent", response_model=UrgentProductsResponse)
async def list_urgent(
    household_id: int | None = None,
    user: User = Depends(require_scope(Permission.rw_produce)),
    db: AsyncSession = Depends(get_db),
) -> UrgentProductsResponse:
    query = select(UrgentProduct).where(UrgentProduct.user_id == user.id)
    if household_id is not None:
        query = query.where(UrgentProduct.household_id == household_id)
    result = await db.execute(query.order_by(UrgentProduct.created_at, UrgentProduct.item_id))
    products = list(result.scalars().all())

    counts = Counter((p.household_id, p.category_id) for p in products)
    # Names are copies, so one category may appear under an old and a new name: newest wins.
    names = {(p.household_id, p.category_id): p.category_name for p in products}
    categories = [
        UrgentCategory(household_id=household, id=category, name=name, count=counts[key])
        for key, name in names.items()
        for household, category in [key]
    ]
    categories.sort(key=lambda c: (c.household_id, c.id is None, (c.name or "").casefold()))
    return UrgentProductsResponse(
        categories=categories,
        items=[UrgentProductResponse.model_validate(p) for p in products],
    )


@router.post("/urgent", response_model=UrgentProductResponse)
async def mark_urgent(
    payload: UrgentProductMark,
    user: User = Depends(require_scope(Permission.rw_produce)),
    db: AsyncSession = Depends(get_db),
) -> UrgentProductResponse:
    """Mark a product urgent. Repeating it refreshes the name and category, not created_at."""
    values = payload.model_dump()
    copies = {k: values[k] for k in ("name", "category_id", "category_name")}
    await db.execute(
        insert(UrgentProduct)
        .values(user_id=user.id, **values)
        .on_conflict_do_update(index_elements=["user_id", "household_id", "item_id"], set_=copies)
    )
    await db.commit()
    product = await db.get_one(UrgentProduct, (user.id, payload.household_id, payload.item_id))
    log.info("product_marked_urgent", user_id=user.id, item_id=payload.item_id)
    return UrgentProductResponse.model_validate(product)


@router.delete("/urgent/{household_id}/{item_id}", status_code=204)
async def clear_urgent(
    household_id: int,
    item_id: int,
    user: User = Depends(require_scope(Permission.rw_produce)),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Idempotent, because several phones may clear the same bought product."""
    await db.execute(
        delete(UrgentProduct).where(
            UrgentProduct.user_id == user.id,
            UrgentProduct.household_id == household_id,
            UrgentProduct.item_id == item_id,
        )
    )
    await db.commit()
