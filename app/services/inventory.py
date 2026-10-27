from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import MovementType, Product, StockMovement, User
from app.services.errors import DomainError, NotFound

ZERO = Decimal("0")


def lock_products(db: Session, shop_id: int, ids: list[int]) -> dict[int, Product]:
    """Row-lock products in id order (stable order prevents deadlocks)."""
    unique = sorted(set(ids))
    rows = db.scalars(
        select(Product).where(Product.shop_id == shop_id, Product.id.in_(unique)).order_by(Product.id).with_for_update()
    ).all()
    found = {p.id: p for p in rows}
    missing = set(unique) - set(found)
    if missing:
        raise NotFound(f"Product {sorted(missing)[0]}")
    return found


def apply_movement(
    db: Session,
    product: Product,
    type_: MovementType,
    delta: Decimal,
    *,
    unit_cost: Decimal | None = None,
    order_id: int | None = None,
    note: str | None = None,
    user: User | None = None,
) -> StockMovement:
    """The only place stock changes. `product` must already be row-locked."""
    new_qty = product.stock_qty + delta
    if new_qty < 0:
        raise DomainError(
            f"Insufficient stock for «{product.name}»: have {product.stock_qty} {product.unit}, need {-delta}"
        )
    product.stock_qty = new_qty
    movement = StockMovement(
        shop_id=product.shop_id,
        product_id=product.id,
        type=type_,
        qty_delta=delta,
        qty_after=new_qty,
        unit_cost=product.cost_price if unit_cost is None else unit_cost,
        order_id=order_id,
        note=note,
        user_id=user.id if user else None,
    )
    db.add(movement)
    return movement


def receive_stock(db: Session, product: Product, qty: Decimal, unit_cost: Decimal, note: str | None, user: User):
    """Arrival: moving-average cost so COGS reflects what stock actually cost."""
    on_hand = product.stock_qty
    product.cost_price = ((on_hand * product.cost_price + qty * unit_cost) / (on_hand + qty)).quantize(Decimal("0.01"))
    return apply_movement(db, product, MovementType.arrival, qty, unit_cost=unit_cost, note=note, user=user)
