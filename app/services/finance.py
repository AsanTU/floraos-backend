from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from app.models import (
    Expense,
    MovementType,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    Shop,
    StockMovement,
    User,
)

ZERO = Decimal("0")
CENT = Decimal("0.01")


def day_bounds(tz: str, start: date, end: date) -> tuple[datetime, datetime]:
    """[start 00:00, end+1 00:00) in the shop's timezone."""
    zone = ZoneInfo(tz)
    return (
        datetime.combine(start, time.min, zone),
        datetime.combine(end + timedelta(days=1), time.min, zone),
    )


def today(tz: str) -> date:
    return datetime.now(ZoneInfo(tz)).date()


def _q(v) -> Decimal:
    return (v or ZERO).quantize(CENT)


def summary(db: Session, shop: Shop, start: date, end: date) -> dict:
    """Single source of truth for every money figure shown in the app.

    Revenue is recognised when an order is completed (not when it is created or paid);
    cash received is tracked separately from payments; receivables are the open balances.
    """
    lo, hi = day_bounds(shop.timezone, start, end)
    done = (Order.shop_id == shop.id, Order.status == OrderStatus.completed, Order.completed_at >= lo, Order.completed_at < hi)

    revenue, orders_count = db.execute(select(func.coalesce(func.sum(Order.total), 0), func.count()).where(*done)).one()
    cogs = db.scalar(
        select(func.coalesce(func.sum(OrderItem.qty * OrderItem.unit_cost), 0))
        .join(Order, Order.id == OrderItem.order_id)
        .where(*done)
    )
    commissions = db.scalar(
        select(func.coalesce(func.sum(Order.total * User.commission_pct / 100), 0))
        .join(User, User.id == Order.florist_id)
        .where(*done)
    )
    writeoffs = db.scalar(
        select(func.coalesce(func.sum(-StockMovement.qty_delta * StockMovement.unit_cost), 0)).where(
            StockMovement.shop_id == shop.id,
            StockMovement.type == MovementType.writeoff,
            StockMovement.created_at >= lo,
            StockMovement.created_at < hi,
        )
    )
    expense_rows = db.execute(
        select(Expense.category, func.sum(Expense.amount))
        .where(Expense.shop_id == shop.id, Expense.spent_on >= start, Expense.spent_on <= end)
        .group_by(Expense.category)
        .order_by(func.sum(Expense.amount).desc())
    ).all()
    expenses = sum((r[1] for r in expense_rows), ZERO)

    cash_rows = db.execute(
        select(Payment.method, func.sum(Payment.amount))
        .where(Payment.shop_id == shop.id, Payment.paid_at >= lo, Payment.paid_at < hi)
        .group_by(Payment.method)
    ).all()

    paid_sq = (
        select(Payment.order_id, func.sum(Payment.amount).label("paid")).group_by(Payment.order_id).subquery()
    )
    receivables = db.scalar(
        select(func.coalesce(func.sum(Order.total - func.coalesce(paid_sq.c.paid, 0)), 0))
        .outerjoin(paid_sq, paid_sq.c.order_id == Order.id)
        .where(Order.shop_id == shop.id, Order.status != OrderStatus.cancelled)
        .where(Order.total - func.coalesce(paid_sq.c.paid, 0) > 0)
    )

    gross_profit = revenue - cogs
    profit = gross_profit - commissions - writeoffs - expenses
    return {
        "period": {"from": start, "to": end},
        "orders_completed": orders_count,
        "revenue": _q(revenue),
        "cogs": _q(cogs),
        "gross_profit": _q(gross_profit),
        "commissions": _q(commissions),
        "writeoff_loss": _q(writeoffs),
        "operating_expenses": _q(expenses),
        "profit": _q(profit),
        "avg_check": _q(revenue / orders_count) if orders_count else _q(ZERO),
        "cash_received": _q(sum((r[1] for r in cash_rows), ZERO)),
        "cash_by_method": {r[0].value: _q(r[1]) for r in cash_rows},
        "receivables": _q(receivables),
        "expenses_by_category": [{"category": c, "amount": _q(a)} for c, a in expense_rows],
    }


def revenue_by_day(db: Session, shop: Shop, start: date, end: date) -> list[dict]:
    lo, hi = day_bounds(shop.timezone, start, end)
    day = cast(func.timezone(shop.timezone, Order.completed_at), Date)
    rows = dict(
        db.execute(
            select(day, func.sum(Order.total)).where(
                Order.shop_id == shop.id,
                Order.status == OrderStatus.completed,
                Order.completed_at >= lo,
                Order.completed_at < hi,
            ).group_by(day)
        ).all()
    )
    out, d = [], start
    while d <= end:
        out.append({"date": d, "revenue": _q(rows.get(d))})
        d += timedelta(days=1)
    return out
