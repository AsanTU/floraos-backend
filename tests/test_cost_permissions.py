"""Owner decision: only owner and manager can change a product's cost / average cost."""
import pytest

from tests.conftest import make_staff
from tests.test_flow import API, new_order, new_product

COST = "31.37"


@pytest.fixture
def shop(client, owner):
    manager_h, _ = make_staff(client, owner, "manager", "m@a.kg")
    florist_h, florist_id = make_staff(client, owner, "florist", "f@a.kg", commission="5")
    courier_h, _ = make_staff(client, owner, "courier", "c@a.kg")
    p = new_product(client, owner, qty="10", cost=COST)
    return dict(owner=owner, manager=manager_h, florist=florist_h, courier=courier_h, florist_id=florist_id, pid=p["id"])


def product(client, h, pid):
    return next(x for x in client.get(f"{API}/products", headers=h, params={"include_inactive": True}).json()["items"] if x["id"] == pid)


def state(client, shop):
    p = product(client, shop["owner"], shop["pid"])
    n = client.get(f"{API}/stock-movements", headers=shop["owner"]).json()["total"]
    return p["cost_price"], p["stock_qty"], n


@pytest.mark.parametrize("who", ["florist", "courier"])
def test_arrival_forbidden_and_nothing_changes(client, shop, who):
    before = state(client, shop)
    r = client.post(f"{API}/products/{shop['pid']}/arrival", headers=shop[who], json={"qty": "5", "unit_cost": "99"})
    assert r.status_code == 403
    assert state(client, shop) == before
    assert before[0] == "31.37"


@pytest.mark.parametrize("who", ["florist", "courier"])
def test_other_cost_changing_calls_forbidden(client, shop, who):
    h, pid = shop[who], shop["pid"]
    before = state(client, shop)
    assert client.patch(f"{API}/products/{pid}", headers=h, json={"cost_price": "1"}).status_code == 403
    assert client.post(f"{API}/products", headers=h, json={"name": "X", "cost_price": "1", "initial_qty": "1"}).status_code == 403
    assert client.patch(f"{API}/staff/{shop['florist_id']}", headers=h, json={"commission_pct": "90"}).status_code == 403
    assert client.post(f"{API}/staff", headers=h, json={"email": "z@a.kg", "full_name": "Zz", "password": "password123", "role": "florist", "commission_pct": "0"}).status_code == 403
    assert state(client, shop) == before


def test_florist_cannot_set_order_item_cost(client, shop):
    h, pid = shop["florist"], shop["pid"]
    items = [{"name": "custom bouquet", "qty": "1", "unit_price": "100", "unit_cost": "1"}]
    assert client.post(f"{API}/orders", headers=h, json={"items": items}).status_code == 403
    assert client.post(f"{API}/orders", headers={**h, "Idempotency-Key": "k:1"}, json={"items": items}).status_code == 403
    o = new_order(client, shop["owner"], pid, "1")
    assert client.patch(f"{API}/orders/{o['id']}", headers=h, json={"items": [{"product_id": pid, "qty": "1", "unit_cost": "1"}]}).status_code == 403
    # explicit null is not a cost input
    assert client.post(f"{API}/orders", headers=h, json={"items": [{"product_id": pid, "qty": "1", "unit_cost": None}]}).status_code == 201
    # the failed attempts created nothing
    assert client.get(f"{API}/orders", headers=shop["owner"]).json()["total"] == 2


def test_florist_orders_still_work_and_snapshot_uses_stored_cost(client, shop):
    h, pid = shop["florist"], shop["pid"]
    key = {"Idempotency-Key": "tg:7:1"}
    body = {"items": [{"product_id": pid, "qty": "2"}]}
    first = client.post(f"{API}/orders", headers={**h, **key}, json=body)
    assert first.status_code == 201
    replay = client.post(f"{API}/orders", headers={**h, **key}, json=body)
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    assert client.post(f"{API}/orders/{first.json()['id']}/status", headers=h, json={"status": "in_progress"}).status_code == 200
    got = client.get(f"{API}/orders/{first.json()['id']}", headers=shop["owner"]).json()
    assert got["items"][0]["unit_cost"] == COST
    assert product(client, shop["owner"], pid)["cost_price"] == COST


def test_florist_writeoff_works_and_keeps_cost(client, shop):
    pid = shop["pid"]
    r = client.post(f"{API}/products/{pid}/writeoff", headers=shop["florist"], json={"qty": "3", "reason": "wilted"})
    assert r.status_code == 200 and r.json()["cost_price"] is None and r.json()["stock_qty"] == "7.000"
    p = product(client, shop["owner"], pid)
    assert p["cost_price"] == COST and p["stock_qty"] == "7.000"
    mv = client.get(f"{API}/stock-movements", headers=shop["owner"], params={"type": "writeoff"}).json()["items"][0]
    assert mv["unit_cost"] == COST  # valued at the stored cost
    # courier still cannot write off
    assert client.post(f"{API}/products/{pid}/writeoff", headers=shop["courier"], json={"qty": "1", "reason": "x!"}).status_code == 403


@pytest.mark.parametrize("who", ["owner", "manager"])
def test_management_arrival_and_cost_changes_unchanged(client, shop, who):
    h, pid = shop[who], shop["pid"]
    r = client.post(f"{API}/products/{pid}/arrival", headers=h, json={"qty": "10", "unit_cost": "50"})
    assert r.status_code == 200
    assert r.json()["cost_price"] == "40.68"  # (10*31.37 + 10*50) / 20 = 40.685, quantized by the unchanged service
    assert r.json()["stock_qty"] == "20.000"
    # PATCH has never accepted cost_price (the field is ignored): cost only moves via arrival / initial stock
    assert client.patch(f"{API}/products/{pid}", headers=h, json={"cost_price": "12", "sale_price": "77"}).json()["cost_price"] == "40.68"
    assert client.post(f"{API}/products", headers=h, json={"name": f"N-{who}", "cost_price": "9", "initial_qty": "2"}).json()["cost_price"] in ("9", "9.00")
    assert client.post(f"{API}/orders", headers=h, json={"items": [{"name": "x", "qty": "1", "unit_price": "10", "unit_cost": "4"}]}).status_code == 201
