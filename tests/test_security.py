from tests.conftest import make_staff
from tests.test_flow import API, new_order, new_product, status


def test_requires_auth(client):
    for path in ("/orders", "/products", "/finance/summary", "/dashboard", "/staff"):
        assert client.get(f"{API}{path}").status_code == 401
    assert client.get(f"{API}/orders", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_login_errors_are_generic(client, owner):
    bad_pw = client.post(f"{API}/auth/login", json={"email": "owner@a.kg", "password": "wrong-password"})
    no_user = client.post(f"{API}/auth/login", json={"email": "nobody@a.kg", "password": "wrong-password"})
    assert bad_pw.status_code == no_user.status_code == 401 and bad_pw.json() == no_user.json()
    assert client.post(f"{API}/auth/register", json={"shop_name": "X1", "full_name": "Dup", "email": "OWNER@a.kg", "password": "password123"}).status_code == 409
    assert client.post(f"{API}/auth/register", json={"shop_name": "X1", "full_name": "Dup", "email": "n@a.kg", "password": "short"}).status_code == 422


def test_tenant_isolation(client, owner, other_owner):
    p = new_product(client, owner)
    o = new_order(client, owner, p["id"])
    client.post(f"{API}/expenses", headers=owner, json={"category": "x", "amount": "10", "spent_on": "2026-01-01"})

    assert client.get(f"{API}/orders/{o['id']}", headers=other_owner).status_code == 404
    assert client.post(f"{API}/orders/{o['id']}/status", headers=other_owner, json={"status": "in_progress"}).status_code == 404
    assert client.post(f"{API}/orders/{o['id']}/payments", headers=other_owner, json={"amount": "1", "method": "cash"}).status_code == 404
    assert client.post(f"{API}/products/{p['id']}/writeoff", headers=other_owner, json={"qty": "1", "reason": "hack"}).status_code == 404
    assert client.patch(f"{API}/products/{p['id']}", headers=other_owner, json={"name": "mine"}).status_code == 404
    assert client.get(f"{API}/orders", headers=other_owner).json()["total"] == 0
    assert client.get(f"{API}/products", headers=other_owner).json()["total"] == 0
    assert client.get(f"{API}/expenses", headers=other_owner).json()["total"] == 0
    assert client.get(f"{API}/stock-movements", headers=other_owner).json()["total"] == 0
    # cannot build an order from another shop's product or staff
    r = client.post(f"{API}/orders", headers=other_owner, json={"items": [{"product_id": p["id"], "qty": "1"}]})
    assert r.status_code == 404
    _, staff_id = make_staff(client, owner, "florist", "f@a.kg")
    r = client.post(f"{API}/orders", headers=other_owner, json={"florist_id": staff_id, "items": [{"name": "custom", "qty": "1", "unit_price": "10"}]})
    assert r.status_code == 422


def test_role_permissions(client, owner):
    florist_h, _ = make_staff(client, owner, "florist", "f@a.kg")
    courier_h, courier_id = make_staff(client, owner, "courier", "c@a.kg")
    p = new_product(client, owner)

    # florist: works with orders/stock, but no money reports, no staff admin, no refunds
    assert client.post(f"{API}/orders", headers=florist_h, json={"items": [{"product_id": p["id"], "qty": "1"}]}).status_code == 201
    assert client.get(f"{API}/finance/summary", headers=florist_h).status_code == 403
    assert client.get(f"{API}/dashboard", headers=florist_h).status_code == 403
    assert client.post(f"{API}/expenses", headers=florist_h, json={"category": "x", "amount": "1", "spent_on": "2026-01-01"}).status_code == 403
    assert client.post(f"{API}/staff", headers=florist_h, json={"email": "z@a.kg", "full_name": "Zz", "password": "password123", "role": "owner"}).status_code == 403
    assert client.post(f"{API}/products", headers=florist_h, json={"name": "new"}).status_code == 403

    # courier: only assigned orders, only delivery transitions
    o1 = new_order(client, owner, p["id"], courier_id=courier_id)
    o2 = new_order(client, owner, p["id"])
    assert [x["id"] for x in client.get(f"{API}/orders", headers=courier_h).json()["items"]] == [o1["id"]]
    assert client.get(f"{API}/orders/{o2['id']}", headers=courier_h).status_code == 404
    assert client.post(f"{API}/orders", headers=courier_h, json={"items": [{"product_id": p["id"], "qty": "1"}]}).status_code == 403
    assert status(client, courier_h, o1["id"], "in_progress").status_code == 403
    for s in ("in_progress", "ready"):
        status(client, owner, o1["id"], s)
    assert status(client, courier_h, o1["id"], "delivering").status_code == 200
    assert status(client, courier_h, o1["id"], "completed").status_code == 200


def test_owner_protection_and_audit(client, owner):
    me = client.get(f"{API}/auth/me", headers=owner).json()
    r = client.patch(f"{API}/staff/{me['id']}", headers=owner, json={"is_active": False})
    assert r.status_code == 409  # cannot lock out the last owner
    p = new_product(client, owner)
    o = new_order(client, owner, p["id"])
    status(client, owner, o["id"], "in_progress")
    log = client.get(f"{API}/audit", headers=owner, params={"entity": "order"}).json()["items"]
    assert [a["action"] for a in log] == ["status", "create"]
    assert log[0]["changes"]["to"] == "in_progress" and log[0]["user_name"] == "Owner"


def test_validation(client, owner):
    p = new_product(client, owner)
    bad = [
        {"items": []},
        {"items": [{"product_id": p["id"], "qty": "0"}]},
        {"items": [{"product_id": p["id"], "qty": "-1"}]},
        {"items": [{"product_id": p["id"], "qty": "1"}], "discount": "-5"},
        {"items": [{"product_id": p["id"], "qty": "1"}], "discount": "99999"},
        {"items": [{"qty": "1"}]},
    ]
    codes = [client.post(f"{API}/orders", headers=owner, json=b).status_code for b in bad]
    assert codes == [422, 422, 422, 422, 422, 422]
    assert client.post(f"{API}/expenses", headers=owner, json={"category": "x", "amount": "0", "spent_on": "2026-01-01"}).status_code == 422
    assert client.post(f"{API}/products", headers=owner, json={"name": p["name"]}).status_code == 409
