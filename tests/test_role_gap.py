"""Pilot hardening 1: cost, commission and staff data are for owner/manager only."""
import pytest

from tests.conftest import make_staff
from tests.test_flow import API, new_order, new_product, status

COST, ARRIVAL_COST = "31.37", "41.73"  # distinctive values we can search response bodies for


@pytest.fixture
def shop(client, owner):
    """owner + manager + florist (commission 7.77) + courier; one product with a cost, an arrival, an assigned order."""
    manager_h, _ = make_staff(client, owner, "manager", "m@a.kg")
    florist_h, florist_id = make_staff(client, owner, "florist", "f@a.kg", commission="7.77")
    courier_h, courier_id = make_staff(client, owner, "courier", "c@a.kg")
    p = new_product(client, owner, qty="100", cost=COST)
    assert client.post(f"{API}/products/{p['id']}/arrival", headers=owner, json={"qty": "10", "unit_cost": ARRIVAL_COST}).status_code == 200
    o = new_order(client, owner, p["id"], "2", florist_id=florist_id, courier_id=courier_id)
    assert status(client, owner, o["id"], "in_progress").status_code == 200
    assert status(client, owner, o["id"], "ready").status_code == 200
    return dict(owner=owner, manager=manager_h, florist=florist_h, courier=courier_h, product=p, order=o)


def snapshot_cost(client, owner, order_id):
    return client.get(f"{API}/orders/{order_id}", headers=owner).json()["items"][0]["unit_cost"]


def test_management_still_gets_cost_data(client, shop):
    snap = snapshot_cost(client, shop["owner"], shop["order"]["id"])
    assert snap != "0.00"
    for who in ("owner", "manager"):
        h = shop[who]
        prod = client.get(f"{API}/products", headers=h).json()["items"][0]
        assert prod["cost_price"] is not None and float(prod["cost_price"]) > 0
        movs = client.get(f"{API}/stock-movements", headers=h).json()["items"]
        assert ARRIVAL_COST in {m["unit_cost"] for m in movs}
        order = client.get(f"{API}/orders/{shop['order']['id']}", headers=h).json()
        assert order["items"][0]["unit_cost"] == snap
        staff = client.get(f"{API}/staff", headers=h)
        assert staff.status_code == 200
        assert {u["commission_pct"] for u in staff.json()} >= {"7.77"}
    csv_text = client.get(f"{API}/products/export.csv", headers=shop["manager"]).text
    assert client.get(f"{API}/products", headers=shop["owner"]).json()["items"][0]["cost_price"] in csv_text


@pytest.mark.parametrize("role", ["florist", "courier"])
def test_staff_list_is_management_only(client, shop, role):
    r = client.get(f"{API}/staff", headers=shop[role])
    assert r.status_code == 403
    assert r.json() == {"detail": "Insufficient permissions"}
    assert "@a.kg" not in r.text and "7.77" not in r.text


@pytest.mark.parametrize("role", ["florist", "courier"])
def test_products_and_movements_have_no_cost_for_front_roles(client, shop, role):
    h = shop[role]
    r = client.get(f"{API}/products", headers=h)
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and all(p["cost_price"] is None for p in items)
    assert items[0]["sale_price"] == "90.00" and items[0]["stock_qty"]  # the rest of the row is intact
    r = client.get(f"{API}/stock-movements", headers=h)
    assert r.status_code == 200
    movs = r.json()["items"]
    assert len(movs) >= 3 and all(m["unit_cost"] is None for m in movs)
    assert all(m["qty_delta"] and m["product_name"] for m in movs)
    low = client.get(f"{API}/products", headers=h, params={"low_only": True, "q": "Роза", "include_inactive": True})
    assert low.status_code == 200 and all(p["cost_price"] is None for p in low.json()["items"])


def test_florist_write_responses_have_no_cost(client, shop):
    # Changed by the cost-permissions decision: a florist can no longer record an arrival (owner/manager only),
    # so the write response that still reaches her is the write-off one.
    h, pid = shop["florist"], shop["product"]["id"]
    wo = client.post(f"{API}/products/{pid}/writeoff", headers=h, json={"qty": "1", "reason": "wilted"})
    assert wo.status_code == 200 and wo.json()["cost_price"] is None
    # owner/manager arrival response still carries the moving-average cost
    arr = client.post(f"{API}/products/{pid}/arrival", headers=shop["manager"], json={"qty": "1", "unit_cost": "50"})
    assert arr.status_code == 200 and arr.json()["cost_price"] not in (None, "0.00")


def test_order_item_cost_hidden_from_front_roles_on_every_order_endpoint(client, shop):
    snap = snapshot_cost(client, shop["owner"], shop["order"]["id"])
    oid, pid = shop["order"]["id"], shop["product"]["id"]
    fh, ch = shop["florist"], shop["courier"]

    def no_cost(r, code=200):
        assert r.status_code == code, r.text
        body = r.json()
        orders = body["items"] if "items" in body and isinstance(body["items"], list) and "number" not in body else [body]
        for o in orders:
            for it in o.get("items", []):
                if "unit_cost" in it:
                    assert it["unit_cost"] is None
        return body

    got = no_cost(client.get(f"{API}/orders/{oid}", headers=fh))
    assert got["items"][0]["unit_price"] == "90.00" and got["items"][0]["line_total"] == "180.00"
    assert got["total"] and got["customer"]["phone"]  # rest of the order intact
    no_cost(client.get(f"{API}/orders/{oid}", headers=ch))                      # courier, own order
    created = no_cost(client.post(f"{API}/orders", headers=fh, json={"items": [{"product_id": pid, "qty": "1"}]}), 201)
    no_cost(client.patch(f"{API}/orders/{created['id']}", headers=fh, json={"notes": "x", "items": [{"product_id": pid, "qty": "2"}]}))
    no_cost(client.post(f"{API}/orders/{oid}/status", headers=ch, json={"status": "delivering"}))
    no_cost(client.post(f"{API}/orders/{created['id']}/status", headers=fh, json={"status": "in_progress"}))
    no_cost(client.get(f"{API}/orders", headers=fh))
    no_cost(client.get(f"{API}/orders", headers=ch))
    # idempotent replay goes through the same serializer
    key = {"Idempotency-Key": "tg:1:1"}
    body = {"items": [{"product_id": pid, "qty": "1"}]}
    no_cost(client.post(f"{API}/orders", headers={**fh, **key}, json=body), 201)
    replay = client.post(f"{API}/orders", headers={**fh, **key}, json=body)
    assert replay.headers["Idempotent-Replay"] == "true"
    no_cost(replay)
    # and the owner still gets the snapshot on the same order
    assert snapshot_cost(client, shop["owner"], oid) == snap


@pytest.mark.parametrize("role", ["florist", "courier"])
def test_no_cost_or_commission_value_in_any_readable_response(client, shop, role):
    """Brute-force net: GET everything the role may reach and search the raw text for the secrets."""
    snap = snapshot_cost(client, shop["owner"], shop["order"]["id"])
    avg = client.get(f"{API}/products", headers=shop["owner"]).json()["items"][0]["cost_price"]
    secrets = {COST, ARRIVAL_COST, snap, avg, "7.77"}
    assert avg not in ("0.00", "90.00") and len(secrets) >= 4
    h, oid = shop[role], shop["order"]["id"]
    paths = ["/auth/me", "/products", "/stock-movements", "/orders", f"/orders/{oid}", "/customers", "/staff",
             "/dashboard", "/finance/summary", "/expenses", "/audit"]
    for path in paths:
        r = client.get(f"{API}{path}", headers=h)
        for s in secrets:
            if path == "/auth/me" and s == "7.77":
                continue
            assert s not in r.text, (role, path, s)


@pytest.mark.parametrize("role", ["florist", "courier"])
def test_exports_are_management_only(client, shop, role):
    for path in ("/products/export.csv", "/orders/export.csv", "/expenses/export.csv"):
        r = client.get(f"{API}{path}", headers=shop[role])
        assert r.status_code == 403, path
        assert COST not in r.text


@pytest.mark.parametrize("role,expected", [("florist", {"/customers": 200}), ("courier", {"/customers": 403})])
def test_other_endpoints_unchanged_for_front_roles(client, shop, role, expected):
    h = shop[role]
    for path, code in expected.items():
        assert client.get(f"{API}{path}", headers=h).status_code == code
    for path in ("/dashboard", "/finance/summary", "/expenses", "/audit"):
        assert client.get(f"{API}{path}", headers=h).status_code == 403, path
