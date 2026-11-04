import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.deps import FRONT_DESK, MANAGEMENT, current_user, require_roles, sees_costs
from app.models import Customer, Order, OrderStatus, Payment, Role, Shop, User
from app.pagination import PageParams, paginate
from app.schemas import OrderCreate, OrderOut, OrderRow, OrderUpdate, Page, PaymentIn, PaymentOut, StatusIn
from app.services import finance, idempotency
from app.services import orders as svc

router = APIRouter(prefix="/orders", tags=["orders"])

# What a courier may do: pick up a ready order and hand it over.
COURIER_TRANSITIONS = {(OrderStatus.ready, OrderStatus.delivering), (OrderStatus.delivering, OrderStatus.completed)}


def _scoped(user: User, order: Order) -> Order:
    """Couriers see only orders assigned to them (404, not 403, to avoid leaking existence)."""
    if user.role == Role.courier and order.courier_id != user.id:
        raise HTTPException(404, "Order not found")
    return order


def _forbid_cost_input(user: User, items) -> None:
    """Item `unit_cost` is financial data (it feeds COGS): only owner/manager may supply it."""
    if not sees_costs(user) and any(i.unit_cost is not None for i in items or ()):
        raise HTTPException(403, "Insufficient permissions to set item costs")


def _out(user: User, order: Order) -> OrderOut:
    """OrderOut for this caller: item unit_cost (the cost snapshot) is for owner/manager only."""
    out = OrderOut.model_validate(order)
    if not sees_costs(user):
        for item in out.items:
            item.unit_cost = None
    return out


def _filtered(
    user, db, q, status, florist_id, courier_id, date_from, date_to, unpaid, shop: Shop
):
    paid = select(Payment.order_id, func.sum(Payment.amount).label("paid")).group_by(Payment.order_id).subquery()
    stmt = (
        select(Order)
        .outerjoin(paid, paid.c.order_id == Order.id)
        .options(selectinload(Order.customer), selectinload(Order.florist), selectinload(Order.courier))
        .where(Order.shop_id == user.shop_id)
        .order_by(Order.id.desc())
    )
    if user.role == Role.courier:
        stmt = stmt.where(Order.courier_id == user.id)
    if q:
        like = f"%{q}%"
        stmt = stmt.outerjoin(Customer, Customer.id == Order.customer_id).where(
            or_(Customer.name.ilike(like), Customer.phone.ilike(like), cast(Order.number, String) == q.lstrip("#"))
        )
    if status:
        stmt = stmt.where(Order.status == status)
    if florist_id:
        stmt = stmt.where(Order.florist_id == florist_id)
    if courier_id:
        stmt = stmt.where(Order.courier_id == courier_id)
    if date_from or date_to:
        lo, hi = finance.day_bounds(shop.timezone, date_from or date(2000, 1, 1), date_to or date(2100, 1, 1))
        stmt = stmt.where(Order.created_at >= lo, Order.created_at < hi)
    if unpaid:
        stmt = stmt.where(Order.status != OrderStatus.cancelled, Order.total - func.coalesce(paid.c.paid, 0) > 0)
    return stmt


@router.get("", response_model=Page[OrderRow])
def list_orders(
    q: str | None = Query(None, max_length=100),
    status: OrderStatus | None = None,
    florist_id: int | None = None,
    courier_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    unpaid: bool = False,
    params: PageParams = Depends(),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    shop = db.get(Shop, user.shop_id)
    stmt = _filtered(user, db, q, status, florist_id, courier_id, date_from, date_to, unpaid, shop)
    rows, total = paginate(db, stmt, params)
    return Page(items=[OrderRow.model_validate(o) for o in rows], total=total, page=params.page, page_size=params.page_size)


@router.get("/export.csv")
def export_orders(
    status: OrderStatus | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    user: User = Depends(require_roles(*MANAGEMENT)),
    db: Session = Depends(get_db),
):
    shop = db.get(Shop, user.shop_id)
    rows = db.scalars(_filtered(user, db, None, status, None, None, date_from, date_to, False, shop)).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["number", "created_at", "status", "customer", "phone", "florist", "total", "paid", "balance"])
    for o in rows:
        w.writerow([
            o.number, o.created_at.isoformat(), o.status.value,
            o.customer.name if o.customer else "", o.customer.phone if o.customer else "",
            o.florist.full_name if o.florist else "", o.total, o.paid, o.balance,
        ])
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=orders.csv"})


@router.post("", response_model=OrderOut, status_code=201)
def create_order(
    body: OrderCreate,
    response: Response,
    idempotency_key: str | None = Header(None, alias=idempotency.HEADER),
    user: User = Depends(require_roles(*FRONT_DESK)),
    db: Session = Depends(get_db),
):
    """201 new order. With an `Idempotency-Key` header: 200 + `Idempotent-Replay: true` for a retry of
    the same request, 409 `idempotency_conflict` for the same key with a different payload,
    422 `invalid_idempotency_key` for a malformed key. Without the header: legacy behaviour."""
    _forbid_cost_input(user, body.items)
    idem = idempotency.parse(idempotency_key, body)
    if idem is None:
        order = svc.create_order(db, user, body.model_dump())
    else:
        order, created = svc.create_order_idempotent(db, user, body.model_dump(), idem)
        if not created:
            response.status_code = 200
            response.headers["Idempotent-Replay"] = "true"
    db.refresh(order)
    return _out(user, order)


@router.get("/{order_id}", response_model=OrderOut)
def get_order(order_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _out(user, _scoped(user, svc.get_order(db, user.shop_id, order_id)))


@router.patch("/{order_id}", response_model=OrderOut)
def update_order(order_id: int, body: OrderUpdate, user: User = Depends(require_roles(*FRONT_DESK)), db: Session = Depends(get_db)):
    _forbid_cost_input(user, body.items)
    order = svc.get_order(db, user.shop_id, order_id)
    svc.update_order(db, user, order, body.model_dump(exclude_unset=True))
    db.refresh(order)
    return _out(user, order)


@router.post("/{order_id}/status", response_model=OrderOut)
def set_status(order_id: int, body: StatusIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    order = _scoped(user, svc.get_order(db, user.shop_id, order_id))
    if user.role == Role.courier and (order.status, body.status) not in COURIER_TRANSITIONS:
        raise HTTPException(403, "Couriers can only mark orders as delivering or completed")
    svc.change_status(db, user, order, body.status, body.reason)
    db.refresh(order)
    return _out(user, order)


@router.post("/{order_id}/payments", response_model=PaymentOut, status_code=201)
def add_payment(order_id: int, body: PaymentIn, user: User = Depends(require_roles(*FRONT_DESK)), db: Session = Depends(get_db)):
    order = svc.get_order(db, user.shop_id, order_id)
    if body.amount < 0 and user.role == Role.florist:
        raise HTTPException(403, "Only a manager or owner can issue refunds")
    return svc.add_payment(db, user, order, body.amount, body.method, body.note)
