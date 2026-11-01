from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import audit
from app.models import (
    Customer,
    MovementType,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    PaymentMethod,
    Shop,
    User,
)
from app.services import idempotency, inventory
from app.services.errors import DomainError, IdempotencyRetry, NotFound

S = OrderStatus
TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    S.new: {S.in_progress, S.cancelled},
    S.in_progress: {S.ready, S.cancelled},
    S.ready: {S.delivering, S.completed, S.cancelled},
    S.delivering: {S.completed, S.cancelled},
    S.completed: set(),
    S.cancelled: set(),
}
CENT = Decimal("0.01")


def get_order(db: Session, shop_id: int, order_id: int) -> Order:
    order = db.scalar(select(Order).where(Order.id == order_id, Order.shop_id == shop_id))
    if order is None:
        raise NotFound("Order")
    return order


def _next_number(db: Session, shop_id: int) -> int:
    # Lock the shop row so concurrent creates cannot take the same number.
    db.execute(select(Shop.id).where(Shop.id == shop_id).with_for_update())
    return (db.scalar(select(func.max(Order.number)).where(Order.shop_id == shop_id)) or 0) + 1


def recalc_total(order: Order) -> None:
    subtotal = sum((i.line_total for i in order.items), Decimal("0"))
    total = subtotal + order.delivery_fee - order.discount
    if total < 0:
        raise DomainError("Discount exceeds order total", 422)
    order.total = total.quantize(CENT)


def resolve_customer(db: Session, shop_id: int, customer_id: int | None, name: str | None, phone: str | None):
    if customer_id is not None:
        c = db.scalar(select(Customer).where(Customer.id == customer_id, Customer.shop_id == shop_id))
        if c is None:
            raise NotFound("Customer")
        return c
    if not name and not phone:
        return None
    if phone:
        c = db.scalar(select(Customer).where(Customer.shop_id == shop_id, Customer.phone == phone))
        if c:
            return c
    c = Customer(shop_id=shop_id, name=name or phone or "—", phone=phone)
    db.add(c)
    db.flush()
    return c


def _validate_staff(db: Session, shop_id: int, user_id: int | None, label: str) -> None:
    if user_id is None:
        return
    ok = db.scalar(select(User.id).where(User.id == user_id, User.shop_id == shop_id, User.is_active.is_(True)))
    if ok is None:
        raise DomainError(f"{label} not found in this shop", 422)


def _build_items(db: Session, shop_id: int, raw_items: list[dict]) -> list[OrderItem]:
    items = []
    product_ids = [i["product_id"] for i in raw_items if i.get("product_id")]
    products = {}
    if product_ids:
        # Existence/tenancy check only; no lock until stock is actually deducted.
        from app.models import Product

        products = {
            p.id: p for p in db.scalars(select(Product).where(Product.shop_id == shop_id, Product.id.in_(product_ids)))
        }
        missing = set(product_ids) - set(products)
        if missing:
            raise NotFound(f"Product {sorted(missing)[0]}")
    for raw in raw_items:
        product = products.get(raw.get("product_id"))
        name = raw.get("name") or (product.name if product else None)
        if not name:
            raise DomainError("Item needs a name or a product", 422)
        price = raw.get("unit_price")
        if price is None:
            price = product.sale_price if product else Decimal("0")
        items.append(
            OrderItem(
                product_id=product.id if product else None,
                name=name,
                qty=raw["qty"],
                unit_price=price,
                unit_cost=raw.get("unit_cost") or Decimal("0"),
            )
        )
    return items


def _order_fields(data: dict, customer: Customer | None) -> dict:
    """Scalar columns of a new order, shared by the legacy path and the claimed-row path."""
    return dict(
        customer_id=customer.id if customer else None,
        florist_id=data.get("florist_id"),
        courier_id=data.get("courier_id"),
        delivery_address=data.get("delivery_address"),
        delivery_at=data.get("delivery_at"),
        delivery_fee=data.get("delivery_fee") or Decimal("0"),
        discount=data.get("discount") or Decimal("0"),
        notes=data.get("notes"),
    )


def create_order(db: Session, user: User, data: dict) -> Order:
    """Legacy path (no Idempotency-Key): unchanged behaviour, no dedupe."""
    _validate_staff(db, user.shop_id, data.get("florist_id"), "Florist")
    _validate_staff(db, user.shop_id, data.get("courier_id"), "Courier")
    customer = resolve_customer(db, user.shop_id, data.get("customer_id"), data.get("customer_name"), data.get("customer_phone"))
    order = Order(
        shop_id=user.shop_id,
        number=_next_number(db, user.shop_id),
        created_by=user.id,
        status=S.new,
        **_order_fields(data, customer),
    )
    order.items = _build_items(db, user.shop_id, data["items"])
    recalc_total(order)
    db.add(order)
    db.flush()
    audit.record(db, user, "order", order.id, "create", {"number": order.number, "total": str(order.total)})
    return order


CLAIM_ATTEMPTS = 3


def create_order_idempotent(db: Session, user: User, data: dict, idem: idempotency.Idem) -> tuple[Order, bool]:
    """Claim-first creation (docs/idempotency-design.md section 5). Returns (order, created).

    The unique key row is inserted BEFORE any other side effect (customer, items, audit), so a loser
    has written nothing and a failing winner rolls its claim back with the request transaction (the
    key is not burned). Must run under READ COMMITTED (see app/db.py)."""
    for _ in range(CLAIM_ATTEMPTS):
        # (1) fast path: an optimisation (replays skip the shop lock), NOT the correctness mechanism.
        existing = idempotency.find(db, user.shop_id, idem.key)
        if existing is not None:
            return idempotency.replay_or_conflict(existing, idem), False

        # Existing shop-row lock + per-shop numbering. A loser takes no number: its claim inserts nothing.
        number = _next_number(db, user.shop_id)
        # (2) the atomic claim: key + fingerprint + order row in ONE statement, conflict = empty result.
        order_id = idempotency.claim(db, shop_id=user.shop_id, number=number, created_by=user.id, idem=idem)
        if order_id is not None:
            order = db.get(Order, order_id)
            _fill_claimed(db, user, order, data)
            audit.record(
                db, user, "order", order.id, "create",
                {"number": order.number, "total": str(order.total), "external_ref": idem.key},
            )
            return order, True
        # LOST: a committed row exists. The next iteration's SELECT is a new READ COMMITTED
        # snapshot and sees the winner's committed order and items.
    raise IdempotencyRetry()


def _fill_claimed(db: Session, user: User, order: Order, data: dict) -> None:
    _validate_staff(db, user.shop_id, data.get("florist_id"), "Florist")
    _validate_staff(db, user.shop_id, data.get("courier_id"), "Courier")
    customer = resolve_customer(db, user.shop_id, data.get("customer_id"), data.get("customer_name"), data.get("customer_phone"))
    for name, value in _order_fields(data, customer).items():
        setattr(order, name, value)
    order.items = _build_items(db, user.shop_id, data["items"])
    recalc_total(order)
    db.flush()


def update_order(db: Session, user: User, order: Order, data: dict) -> Order:
    editable = {"customer_id", "delivery_address", "delivery_at", "notes", "florist_id", "courier_id"}
    if order.status in (S.completed, S.cancelled):
        raise DomainError(f"Order is {order.status.value} and can no longer be edited")
    changes: dict = {}

    if "florist_id" in data:
        _validate_staff(db, user.shop_id, data["florist_id"], "Florist")
    if "courier_id" in data:
        _validate_staff(db, user.shop_id, data["courier_id"], "Courier")
    for key in editable & data.keys():
        if getattr(order, key) != data[key]:
            changes[key] = [str(getattr(order, key)), str(data[key])]
            setattr(order, key, data[key])

    money_or_items = {"items", "delivery_fee", "discount"} & data.keys()
    if money_or_items:
        if order.status != S.new:
            raise DomainError("Items and prices can only be changed while the order is new")
        if "items" in data:
            order.items = _build_items(db, user.shop_id, data["items"])
        for key in ("delivery_fee", "discount"):
            if key in data and data[key] is not None:
                changes[key] = [str(getattr(order, key)), str(data[key])]
                setattr(order, key, data[key])
        recalc_total(order)
        changes["total"] = str(order.total)

    if changes:
        audit.record(db, user, "order", order.id, "update", changes)
    db.flush()
    return order


def _deduct_stock(db: Session, user: User, order: Order) -> None:
    need: dict[int, Decimal] = defaultdict(Decimal)
    for item in order.items:
        if item.product_id:
            need[item.product_id] += item.qty
    if not need:
        return
    products = inventory.lock_products(db, order.shop_id, list(need))
    for item in order.items:
        if item.product_id:
            item.unit_cost = products[item.product_id].cost_price
    for pid, qty in need.items():
        inventory.apply_movement(
            db, products[pid], MovementType.order, -qty, order_id=order.id, note=f"Order #{order.number}", user=user
        )
    order.stock_deducted = True


def _return_stock(db: Session, user: User, order: Order) -> None:
    returned: dict[int, tuple[Decimal, Decimal]] = {}
    for item in order.items:
        if item.product_id:
            qty, cost_sum = returned.get(item.product_id, (Decimal("0"), Decimal("0")))
            returned[item.product_id] = (qty + item.qty, cost_sum + item.qty * item.unit_cost)
    if not returned:
        return
    products = inventory.lock_products(db, order.shop_id, list(returned))
    for pid, (qty, cost_sum) in returned.items():
        inventory.apply_movement(
            db,
            products[pid],
            MovementType.order_return,
            qty,
            unit_cost=(cost_sum / qty).quantize(CENT),
            order_id=order.id,
            note=f"Order #{order.number} cancelled",
            user=user,
        )
    order.stock_deducted = False


def change_status(db: Session, user: User, order: Order, target: OrderStatus, reason: str | None = None) -> Order:
    if target not in TRANSITIONS[order.status]:
        raise DomainError(f"Cannot move order from {order.status.value} to {target.value}")
    previous = order.status

    if target == S.in_progress:
        if not order.items:
            raise DomainError("Order has no items")
        _deduct_stock(db, user, order)
    elif target == S.cancelled and order.stock_deducted:
        _return_stock(db, user, order)
    elif target == S.completed:
        order.completed_at = datetime.now(timezone.utc)

    order.status = target
    audit.record(db, user, "order", order.id, "status", {"from": previous.value, "to": target.value, "reason": reason})
    db.flush()
    return order


def add_payment(db: Session, user: User, order: Order, amount: Decimal, method: PaymentMethod, note: str | None) -> Payment:
    if order.status == S.cancelled:
        raise DomainError("Cannot take payment on a cancelled order")
    # Serialize payments per order so two concurrent payments cannot overpay.
    db.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    db.refresh(order, ["payments"])
    if amount > 0 and order.paid + amount > order.total:
        raise DomainError(f"Payment exceeds balance due ({order.balance})")
    if amount < 0 and order.paid + amount < 0:
        raise DomainError("Refund exceeds amount paid")
    payment = Payment(shop_id=order.shop_id, order_id=order.id, amount=amount, method=method, note=note, user_id=user.id)
    order.payments.append(payment)
    db.flush()
    audit.record(db, user, "payment", payment.id, "create", {"order": order.number, "amount": str(amount), "method": method.value})
    return payment
