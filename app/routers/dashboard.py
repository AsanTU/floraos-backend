from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from pydantic_core import to_jsonable_python
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.deps import MANAGEMENT, is_reports_key, require_roles
from app.models import AuditLog, Order, OrderStatus, Product, Shop, User
from app.schemas import AuditOut, OrderRow, Page, ProductOut
from app.pagination import PageParams, paginate
from app.services import finance

router = APIRouter(tags=["dashboard"])
manager = require_roles(*MANAGEMENT)


@router.get("/dashboard")
def dashboard(request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    shop = db.get(Shop, user.shop_id)
    today = finance.today(shop.timezone)
    low = db.scalars(
        select(Product)
        .where(Product.shop_id == shop.id, Product.is_active, Product.min_qty > 0, Product.stock_qty <= Product.min_qty)
        .order_by(Product.stock_qty / Product.min_qty, Product.name)
        .limit(10)
    ).all()
    recent = db.scalars(
        select(Order)
        .options(selectinload(Order.customer), selectinload(Order.florist), selectinload(Order.courier))
        .where(Order.shop_id == shop.id)
        .order_by(Order.id.desc())
        .limit(8)
    ).all()
    by_status = dict(
        db.execute(select(Order.status, func.count()).where(Order.shop_id == shop.id).group_by(Order.status)).all()
    )
    # A `reports` key (the bot) gets the figures only: no customer names/phones, no cost prices.
    reports_only = is_reports_key(request)
    return to_jsonable_python({
        "currency": shop.currency,
        "today": finance.summary(db, shop, today, today),
        "month": finance.summary(db, shop, today.replace(day=1), today),
        "revenue_last_14_days": finance.revenue_by_day(db, shop, today - timedelta(days=13), today),
        "orders_by_status": {s.value: by_status.get(s, 0) for s in OrderStatus},
        "recent_orders": [] if reports_only else [OrderRow.model_validate(o) for o in recent],
        "low_stock": [
            ProductOut.model_validate(p).model_copy(
                update={"low_stock": True, **({"cost_price": None} if reports_only else {})}
            )
            for p in low
        ],
    })


@router.get("/audit", response_model=Page[AuditOut])
def audit_log(
    entity: str | None = None,
    params: PageParams = Depends(),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    stmt = (
        select(AuditLog)
        .options(selectinload(AuditLog.user))
        .where(AuditLog.shop_id == user.shop_id)
        .order_by(AuditLog.id.desc())
    )
    if entity:
        stmt = stmt.where(AuditLog.entity == entity)
    rows, total = paginate(db, stmt, params)
    items = [
        AuditOut(
            id=a.id, user_id=a.user_id, user_name=a.user.full_name if a.user else None, entity=a.entity,
            entity_id=a.entity_id, action=a.action, changes=a.changes, created_at=a.created_at,
        )
        for a in rows
    ]
    return Page(items=items, total=total, page=params.page, page_size=params.page_size)
