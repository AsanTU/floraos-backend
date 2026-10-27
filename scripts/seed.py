"""Create a demo shop with realistic data:  python -m scripts.seed
Login: demo@floraos.kg / demo12345"""
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Expense, Product, Role, Shop, User
from app.security import hash_password
from app.services import inventory
from app.services import orders as svc

PRODUCTS = [  # name, unit, qty, cost, price, min
    ("Роза красная 60см", "шт", 120, 35, 95, 30), ("Роза белая 60см", "шт", 80, 35, 95, 25),
    ("Пион розовый", "шт", 40, 120, 280, 15), ("Эвкалипт", "веточка", 60, 20, 55, 20),
    ("Упаковка крафт", "шт", 100, 15, 40, 20), ("Лента атласная", "м", 50, 8, 25, 10),
]


def main():
    db = SessionLocal()
    if db.scalar(select(User).where(User.email == "demo@floraos.kg")):
        print("Demo shop already exists"); return
    shop = Shop(name="Бишкек Центр (демо)")
    owner = User(shop=shop, email="demo@floraos.kg", password_hash=hash_password("demo12345"), full_name="Демо Владелец", role=Role.owner)
    florist = User(shop=shop, email="florist@floraos.kg", password_hash=hash_password("demo12345"), full_name="Айжан", role=Role.florist, commission_pct=Decimal("8"))
    courier = User(shop=shop, email="courier@floraos.kg", password_hash=hash_password("demo12345"), full_name="Бакыт", role=Role.courier)
    db.add_all([shop, owner, florist, courier]); db.flush()
    prods = []
    for name, unit, q, cost, price, mn in PRODUCTS:
        p = Product(shop_id=shop.id, name=name, unit=unit, cost_price=cost, sale_price=price, min_qty=mn)
        db.add(p); db.flush()
        inventory.receive_stock(db, p, Decimal(q), Decimal(cost), "Начальный остаток", owner)
        prods.append(p)
    for i, (cust, phone, picks) in enumerate([
        ("Айгуль", "+996555100200", [(0, 15), (3, 5), (4, 1)]), ("Эркин", "+996700300400", [(2, 5), (5, 2)]),
        ("Нурлан", "+996555500600", [(1, 25), (4, 1)]),
    ]):
        o = svc.create_order(db, owner, {"customer_name": cust, "customer_phone": phone, "florist_id": florist.id, "courier_id": courier.id,
            "delivery_fee": Decimal("150"), "items": [{"product_id": prods[k].id, "qty": Decimal(n)} for k, n in picks]})
        for s in ("in_progress", "ready", "delivering", "completed")[: 4 - i]:
            svc.change_status(db, owner, o, __import__("app.models", fromlist=["OrderStatus"]).OrderStatus(s))
        svc.add_payment(db, owner, o, o.total if i == 0 else o.total / 2, __import__("app.models", fromlist=["PaymentMethod"]).PaymentMethod.card, None)
    for cat, amt, ago in [("Аренда", 25000, 3), ("Зарплата", 18000, 2), ("Реклама", 3500, 1)]:
        db.add(Expense(shop_id=shop.id, category=cat, amount=amt, spent_on=date.today() - timedelta(days=ago), created_by=owner.id))
    db.commit(); print("Seeded demo shop: demo@floraos.kg / demo12345")


if __name__ == "__main__":
    main()
