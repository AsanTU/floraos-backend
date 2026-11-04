import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.deps import FRONT_DESK, MANAGEMENT, current_user, require_roles, sees_costs
from app.models import MovementType, Product, Role, Shop, StockMovement, User
from app.pagination import PageParams, paginate
from app.schemas import ArrivalIn, MovementOut, Page, ProductIn, ProductOut, ProductUpdate, WriteoffIn
from app.services import finance, inventory
from app.services.errors import DomainError, NotFound

router = APIRouter(tags=["inventory"])


def _product_out(p: Product, user: User) -> ProductOut:
    out = ProductOut.model_validate(p)
    if not sees_costs(user):
        out.cost_price = None
    out.low_stock = p.is_active and p.min_qty > 0 and p.stock_qty <= p.min_qty
    return out


def _get(db: Session, user: User, product_id: int) -> Product:
    p = db.scalar(select(Product).where(Product.id == product_id, Product.shop_id == user.shop_id))
    if p is None:
        raise NotFound("Product")
    return p


@router.get("/products", response_model=Page[ProductOut])
def list_products(
    q: str | None = Query(None, max_length=100),
    low_only: bool = False,
    include_inactive: bool = False,
    params: PageParams = Depends(),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Product).where(Product.shop_id == user.shop_id).order_by(Product.name)
    if not include_inactive:
        stmt = stmt.where(Product.is_active)
    if q:
        stmt = stmt.where(Product.name.ilike(f"%{q}%"))
    if low_only:
        stmt = stmt.where(Product.min_qty > 0, Product.stock_qty <= Product.min_qty)
    rows, total = paginate(db, stmt, params)
    return Page(items=[_product_out(p, user) for p in rows], total=total, page=params.page, page_size=params.page_size)


@router.post("/products", response_model=ProductOut, status_code=201)
def create_product(body: ProductIn, user: User = Depends(require_roles(*MANAGEMENT)), db: Session = Depends(get_db)):
    p = Product(
        shop_id=user.shop_id,
        name=body.name.strip(),
        unit=body.unit,
        min_qty=body.min_qty,
        cost_price=body.cost_price,
        sale_price=body.sale_price,
    )
    db.add(p)
    try:
        db.flush()
    except IntegrityError:
        raise DomainError(f"Product «{p.name}» already exists")
    if body.initial_qty > 0:
        inventory.receive_stock(db, p, body.initial_qty, body.cost_price, "Initial stock", user)
        p.cost_price = body.cost_price
    audit.record(db, user, "product", p.id, "create", {"name": p.name})
    return _product_out(p, user)


@router.patch("/products/{product_id}", response_model=ProductOut)
def update_product(
    product_id: int, body: ProductUpdate, user: User = Depends(require_roles(*MANAGEMENT)), db: Session = Depends(get_db)
):
    p = _get(db, user, product_id)
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(p, k, v)
    try:
        db.flush()
    except IntegrityError:
        raise DomainError("A product with this name already exists")
    audit.record(db, user, "product", p.id, "update", {k: str(v) for k, v in data.items()})
    return _product_out(p, user)


@router.post("/products/{product_id}/arrival", response_model=ProductOut)
def arrival(product_id: int, body: ArrivalIn, user: User = Depends(require_roles(*MANAGEMENT)), db: Session = Depends(get_db)):
    # Owner/manager only: an arrival carries the purchase price and moves the product's average cost.
    p = inventory.lock_products(db, user.shop_id, [_get(db, user, product_id).id])[product_id]
    inventory.receive_stock(db, p, body.qty, body.unit_cost, body.note, user)
    audit.record(db, user, "product", p.id, "arrival", {"qty": str(body.qty), "unit_cost": str(body.unit_cost)})
    return _product_out(p, user)


@router.post("/products/{product_id}/writeoff", response_model=ProductOut)
def writeoff(product_id: int, body: WriteoffIn, user: User = Depends(require_roles(*FRONT_DESK)), db: Session = Depends(get_db)):
    p = inventory.lock_products(db, user.shop_id, [_get(db, user, product_id).id])[product_id]
    inventory.apply_movement(db, p, MovementType.writeoff, -body.qty, note=body.reason, user=user)
    audit.record(db, user, "product", p.id, "writeoff", {"qty": str(body.qty), "reason": body.reason})
    return _product_out(p, user)


def _movements_stmt(user: User, product_id, type_, start, end, tz):
    stmt = (
        select(StockMovement).where(StockMovement.shop_id == user.shop_id).order_by(StockMovement.id.desc())
    )
    if product_id:
        stmt = stmt.where(StockMovement.product_id == product_id)
    if type_:
        stmt = stmt.where(StockMovement.type == type_)
    if start or end:
        lo, hi = finance.day_bounds(tz, start or date(2000, 1, 1), end or date(2100, 1, 1))
        stmt = stmt.where(StockMovement.created_at >= lo, StockMovement.created_at < hi)
    return stmt


def _movement_out(m: StockMovement, user: User) -> MovementOut:
    out = MovementOut(**{**{c: getattr(m, c) for c in MovementOut.model_fields if c != "product_name"}, "product_name": m.product.name})
    if not sees_costs(user):
        out.unit_cost = None
    return out


@router.get("/stock-movements", response_model=Page[MovementOut])
def list_movements(
    product_id: int | None = None,
    type: MovementType | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    params: PageParams = Depends(),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    shop = db.get(Shop, user.shop_id)
    rows, total = paginate(db, _movements_stmt(user, product_id, type, date_from, date_to, shop.timezone), params)
    return Page(items=[_movement_out(m, user) for m in rows], total=total, page=params.page, page_size=params.page_size)


@router.get("/products/export.csv")
def export_products(user: User = Depends(require_roles(*MANAGEMENT)), db: Session = Depends(get_db)):
    rows = db.scalars(select(Product).where(Product.shop_id == user.shop_id).order_by(Product.name)).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "unit", "stock_qty", "min_qty", "cost_price", "sale_price", "active"])
    for p in rows:
        w.writerow([p.name, p.unit, p.stock_qty, p.min_qty, p.cost_price, p.sale_price, p.is_active])
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=inventory.csv"})
