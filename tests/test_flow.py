"""The pilot chain: order -> stock movements -> payment & expenses -> profit -> dashboard."""
from decimal import Decimal

from tests.conftest import make_staff

API = "/api/v1"


def D(x):
    return Decimal(str(x))


def new_product(client, h, name="Роза красная", qty="100", cost="30", price="90", min_qty="20"):
    r = client.post(f"{API}/products", headers=h, json={"name": name, "initial_qty": qty, "cost_price": cost, "sale_price": price, "min_qty": min_qty})
    assert r.status_code == 201, r.text
    return r.json()


def new_order(client, h, product_id, qty="10", **extra):
    body = {"customer_name": "Айгуль", "customer_phone": "+996555000111", "items": [{"product_id": product_id, "qty": qty}], **extra}
    r = client.post(f"{API}/orders", headers=h, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def status(client, h, oid, s):
    return client.post(f"{API}/orders/{oid}/status", headers=h, json={"status": s})


def test_full_chain(client, owner):
    florist_h, florist_id = make_staff(client, owner, "florist", "f@a.kg", commission="10")
    p = new_product(client, owner)
    order = new_order(client, owner, p["id"], "10", delivery_fee="100", florist_id=florist_id)
    assert D(order["total"]) == D("1000.00")  # 10 x 90 + 100 delivery
    assert order["customer"]["name"] == "Айгуль"

    # stock untouched until the order goes into work
    assert D(client.get(f"{API}/products", headers=owner).json()["items"][0]["stock_qty"]) == 100

    assert status(client, owner, order["id"], "in_progress").status_code == 200
    prod = client.get(f"{API}/products", headers=owner).json()["items"][0]
    assert D(prod["stock_qty"]) == 90

    # payments: partial then rest; overpay rejected
    oid = order["id"]
    assert client.post(f"{API}/orders/{oid}/payments", headers=owner, json={"amount": "400", "method": "cash"}).status_code == 201
    assert client.post(f"{API}/orders/{oid}/payments", headers=owner, json={"amount": "700", "method": "card"}).status_code == 409
    assert client.post(f"{API}/orders/{oid}/payments", headers=owner, json={"amount": "600", "method": "card"}).status_code == 201

    for s in ("ready", "delivering", "completed"):
        assert status(client, owner, oid, s).status_code == 200

    r = client.post(f"{API}/expenses", headers=owner, json={"category": "Аренда", "amount": "150", "spent_on": client.get(f"{API}/finance/summary", headers=owner).json()["period"]["to"]})
    assert r.status_code == 201

    s = client.get(f"{API}/finance/summary", headers=owner).json()
    assert D(s["revenue"]) == D("1000.00")
    assert D(s["cogs"]) == D("300.00")           # 10 x 30
    assert D(s["commissions"]) == D("100.00")    # 10% of 1000
    assert D(s["operating_expenses"]) == D("150.00")
    assert D(s["profit"]) == D("450.00")         # 1000-300-100-150
    assert D(s["cash_received"]) == D("1000.00")
    assert D(s["receivables"]) == D("0.00")

    d = client.get(f"{API}/dashboard", headers=owner).json()
    assert D(d["today"]["profit"]) == D("450.00")
    assert d["orders_by_status"]["completed"] == 1
    assert D(d["revenue_last_14_days"][-1]["revenue"]) == D("1000.00")
    assert d["recent_orders"][0]["number"] == 1
    assert {x["name"] for x in d["low_stock"]} == set()  # 90 > min 20


def test_cancel_returns_stock_and_ledger_is_consistent(client, owner):
    p = new_product(client, owner, qty="50")
    o = new_order(client, owner, p["id"], "5")
    status(client, owner, o["id"], "in_progress")
    assert status(client, owner, o["id"], "cancelled").status_code == 200
    assert D(client.get(f"{API}/products", headers=owner).json()["items"][0]["stock_qty"]) == 50
    moves = client.get(f"{API}/stock-movements", headers=owner, params={"product_id": p["id"]}).json()["items"]
    assert [m["type"] for m in moves] == ["order_return", "order", "arrival"]
    assert sum(D(m["qty_delta"]) for m in moves) == 50
    assert D(moves[0]["qty_after"]) == 50


def test_insufficient_stock_blocks_and_rolls_back(client, owner):
    a = new_product(client, owner, "Роза", qty="100")
    b = new_product(client, owner, "Пион", qty="2", price="200")
    r = client.post(f"{API}/orders", headers=owner, json={"items": [{"product_id": a["id"], "qty": "10"}, {"product_id": b["id"], "qty": "5"}]})
    oid = r.json()["id"]
    res = status(client, owner, oid, "in_progress")
    assert res.status_code == 409 and "Insufficient stock" in res.json()["detail"]
    items = {p["name"]: D(p["stock_qty"]) for p in client.get(f"{API}/products", headers=owner).json()["items"]}
    assert items == {"Роза": 100, "Пион": 2}  # nothing partially deducted
    assert client.get(f"{API}/orders/{oid}", headers=owner).json()["status"] == "new"


def test_invalid_transitions_and_editing_rules(client, owner):
    p = new_product(client, owner)
    o = new_order(client, owner, p["id"])
    assert status(client, owner, o["id"], "completed").status_code == 409
    status(client, owner, o["id"], "in_progress")
    r = client.patch(f"{API}/orders/{o['id']}", headers=owner, json={"discount": "50"})
    assert r.status_code == 409
    assert client.patch(f"{API}/orders/{o['id']}", headers=owner, json={"notes": "позвонить"}).status_code == 200


def test_writeoff_and_arrival_affect_cost_and_profit(client, owner):
    p = new_product(client, owner, qty="10", cost="20")
    r = client.post(f"{API}/products/{p['id']}/arrival", headers=owner, json={"qty": "10", "unit_cost": "40"})
    assert D(r.json()["cost_price"]) == D("30.00")  # moving average
    assert client.post(f"{API}/products/{p['id']}/writeoff", headers=owner, json={"qty": "4", "reason": "увяли"}).status_code == 200
    assert client.post(f"{API}/products/{p['id']}/writeoff", headers=owner, json={"qty": "100", "reason": "x!"}).status_code == 409
    s = client.get(f"{API}/finance/summary", headers=owner).json()
    assert D(s["writeoff_loss"]) == D("120.00")
    assert D(s["profit"]) == D("-120.00")


def test_receivables_and_unpaid_filter(client, owner):
    p = new_product(client, owner)
    o = new_order(client, owner, p["id"], "2")
    client.post(f"{API}/orders/{o['id']}/payments", headers=owner, json={"amount": "80", "method": "cash"})
    s = client.get(f"{API}/finance/summary", headers=owner).json()
    assert D(s["receivables"]) == D("100.00")
    assert client.get(f"{API}/orders", headers=owner, params={"unpaid": True}).json()["total"] == 1


def test_search_filter_pagination_export(client, owner):
    p = new_product(client, owner, qty="1000")
    for _ in range(5):
        new_order(client, owner, p["id"], "1")
    page = client.get(f"{API}/orders", headers=owner, params={"page_size": 2, "page": 3}).json()
    assert page["total"] == 5 and len(page["items"]) == 1
    assert client.get(f"{API}/orders", headers=owner, params={"q": "996555000111"}).json()["total"] == 5
    assert client.get(f"{API}/orders", headers=owner, params={"q": "#3"}).json()["total"] == 1
    csv = client.get(f"{API}/orders/export.csv", headers=owner)
    assert csv.status_code == 200 and csv.text.count("\n") == 6
    assert client.get(f"{API}/customers", headers=owner).json()["items"][0]["orders_count"] == 5


def test_concurrent_orders_cannot_oversell(client, owner):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from app.main import app

    p = new_product(client, owner, qty="10")
    ids = [new_order(client, owner, p["id"], "3")["id"] for _ in range(8)]

    def go(oid):
        return status(TestClient(app), owner, oid, "in_progress").status_code

    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(go, ids))
    assert codes.count(200) == 3 and codes.count(409) == 5
    assert D(client.get(f"{API}/products", headers=owner).json()["items"][0]["stock_qty"]) == 1
    moves = client.get(f"{API}/stock-movements", headers=owner, params={"product_id": p["id"], "page_size": 50}).json()["items"]
    assert sum(D(m["qty_delta"]) for m in moves) == 1  # ledger matches the balance
