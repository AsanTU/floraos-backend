from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.deps import FRONT_DESK, require_roles
from app.models import Customer, Order, OrderStatus, User
from app.pagination import PageParams, paginate
from app.schemas import CustomerIn, CustomerOut, CustomerStats, CustomerUpdate, Page
from app.services.errors import NotFound

router = APIRouter(prefix="/customers", tags=["customers"])


def _stats(db: Session, customers: list[Customer]) -> list[CustomerStats]:
    ids = [c.id for c in customers]
    rows = {}
    if ids:
        rows = {
            r.customer_id: r
            for r in db.execute(
                select(
                    Order.customer_id,
                    func.count().label("n"),
                    func.coalesce(func.sum(Order.total).filter(Order.status == OrderStatus.completed), 0).label("spent"),
                    func.max(Order.created_at).label("last"),
                )
                .where(Order.customer_id.in_(ids), Order.status != OrderStatus.cancelled)
                .group_by(Order.customer_id)
            )
        }
    out = []
    for c in customers:
        r = rows.get(c.id)
        out.append(
            CustomerStats(
                **CustomerOut.model_validate(c).model_dump(),
                orders_count=r.n if r else 0,
                total_spent=r.spent if r else 0,
                last_order_at=r.last if r else None,
            )
        )
    return out


@router.get("", response_model=Page[CustomerStats])
def list_customers(
    q: str | None = Query(None, max_length=100),
    params: PageParams = Depends(),
    user: User = Depends(require_roles(*FRONT_DESK)),
    db: Session = Depends(get_db),
):
    stmt = select(Customer).where(Customer.shop_id == user.shop_id).order_by(Customer.name)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Customer.name.ilike(like), cast(Customer.phone, String).ilike(like)))
    rows, total = paginate(db, stmt, params)
    return Page(items=_stats(db, rows), total=total, page=params.page, page_size=params.page_size)


@router.post("", response_model=CustomerOut, status_code=201)
def create_customer(body: CustomerIn, user: User = Depends(require_roles(*FRONT_DESK)), db: Session = Depends(get_db)):
    c = Customer(shop_id=user.shop_id, **body.model_dump())
    db.add(c)
    db.flush()
    audit.record(db, user, "customer", c.id, "create", {"name": c.name})
    return c


@router.patch("/{customer_id}", response_model=CustomerOut)
def update_customer(
    customer_id: int, body: CustomerUpdate, user: User = Depends(require_roles(*FRONT_DESK)), db: Session = Depends(get_db)
):
    c = db.scalar(select(Customer).where(Customer.id == customer_id, Customer.shop_id == user.shop_id))
    if c is None:
        raise NotFound("Customer")
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(c, k, v)
    audit.record(db, user, "customer", c.id, "update", {k: str(v) for k, v in data.items()})
    return c
