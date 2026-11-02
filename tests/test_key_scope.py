"""Read-only scope for service keys."""
import subprocess
import sys

import pytest
from sqlalchemy import func, select, text

from app.db import SessionLocal, engine
from app.models import ApiKey, Customer, Expense, Order, Payment, Product, StockMovement, User
from scripts.create_bot_key import create_key, revoke_keys, set_scope
from tests.test_bot_auth import key_headers
from tests.test_flow import API, new_order, new_product


def mint(shop_id, scope="read"):
    with SessionLocal() as db:
        token, key = create_key(db, shop_id, "bot", scope)
        db.commit()
        return token, key.id, key.key_prefix


def counts():
    with SessionLocal() as db:
        return tuple(db.scalar(select(func.count()).select_from(m)) for m in (Order, Customer, Expense, Payment, Product, StockMovement, User))


@pytest.fixture
def fx(client, owner):
    p = new_product(client, owner)
    o = new_order(client, owner, p["id"], "1")
    e = client.post(f"{API}/expenses", headers=owner, json={"category": "rent", "amount": "10", "spent_on": "2026-10-01"})
    assert e.status_code == 201
    return p, o, e.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def requests_matrix(p, o, e):
    return [
        ("post", "/orders", {"customer_name": "X", "items": [{"product_id": p["id"], "qty": "1"}]}),
        ("post", "/customers", {"name": "New Customer", "phone": "+996555123456"}),
        ("post", "/expenses", {"category": "rent", "amount": "5", "spent_on": "2026-10-02"}),
        ("patch", f"/orders/{o['id']}", {"notes": "hacked"}),
        ("delete", f"/expenses/{e['id']}", None),
        ("post", f"/orders/{o['id']}/status", {"status": "confirmed"}),
        ("post", f"/orders/{o['id']}/payments", {"amount": "10", "method": "cash"}),
        ("post", f"/products/{p['id']}/arrival", {"qty": "5", "unit_cost": "30"}),
        ("post", "/staff", {"email": "s@a.kg", "full_name": "S", "password": "password123", "role": "florist", "commission_pct": "0"}),
        ("post", "/auth/register", {"shop_name": "Evil", "full_name": "E", "email": "e@evil.kg", "password": "password123"}),
    ]


@pytest.mark.parametrize("mk", [key_headers, bearer])
def test_read_key_can_read(client, fx, mk):
    token, _, _ = mint(1)
    for path in ("/dashboard", "/orders", "/products", "/finance/summary", "/customers", "/expenses/export.csv"):
        r = client.get(f"{API}{path}", headers=mk(token))
        assert r.status_code == 200, path
    assert client.head(f"{API}/orders", headers=mk(token)).status_code in (200, 405)


@pytest.mark.parametrize("mk", [key_headers, bearer])
def test_read_key_cannot_write(client, fx, mk):
    p, o, e = fx
    token, _, _ = mint(1)
    before = counts()
    with SessionLocal() as db:
        status_before = db.get(Order, o["id"]).status
    for method, path, body in requests_matrix(p, o, e):
        r = getattr(client, method)(f"{API}{path}", headers=mk(token), **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (method, path, r.text)
        assert r.json() == {"detail": "Read-only key"}
    assert counts() == before
    with SessionLocal() as db:
        assert db.get(Order, o["id"]).status == status_before
        assert db.get(Order, o["id"]).notes != "hacked"


def test_write_key_can_write(client, fx):
    p, o, e = fx
    token, _, _ = mint(1, "write")
    r = client.post(f"{API}/customers", headers=key_headers(token), json={"name": "New Customer", "phone": "+996555123456"})
    assert r.status_code == 201
    assert client.post(f"{API}/expenses", headers=bearer(token), json={"category": "x", "amount": "5", "spent_on": "2026-10-02"}).status_code == 201
    assert client.delete(f"{API}/expenses/{e['id']}", headers=key_headers(token)).status_code == 204


def test_jwt_unaffected(client, owner):
    assert client.post(f"{API}/customers", headers=owner, json={"name": "J"}).status_code == 201


def test_bad_keys_still_401_on_writes(client, fx):
    p, o, e = fx
    token, _, prefix = mint(1)
    body = {"name": "N"}
    for h in ({"X-API-Key": "fos_nonsense"}, {}, {"X-API-Key": token[:-1] + ("A" if token[-1] != "A" else "B")}):
        assert client.post(f"{API}/customers", headers=h, json=body).status_code == 401
    with SessionLocal() as db:
        revoke_keys(db, prefix)
        db.commit()
    r = client.post(f"{API}/customers", headers=key_headers(token), json=body)
    assert r.status_code == 401 and r.json()["detail"] == "Not authenticated"


def test_read_key_still_tenant_scoped(client, owner, other_owner):
    pb = new_product(client, other_owner, name="Rose B")
    ob = new_order(client, other_owner, pb["id"], "1")
    token, _, _ = mint(1)
    assert client.get(f"{API}/orders/{ob['id']}", headers=key_headers(token)).status_code == 404


def test_db_stores_scope_and_script_default_is_read(client, owner):
    t1, k1, _ = mint(1, "write")
    with SessionLocal() as db:
        _, key = create_key(db, 1, "explicit", "read")
        db.commit()
        assert key.scope == "read"
        assert db.get(ApiKey, k1).scope == "write"
    with engine.connect() as c:
        assert sorted(r[0] for r in c.execute(text("SELECT scope FROM api_keys"))) == ["read", "write"]
    with pytest.raises(ValueError):
        with SessionLocal() as db:
            create_key(db, 1, "bad", "admin")


def test_set_scope_downgrades_existing_key(client, fx):
    token, kid, prefix = mint(1, "write")
    assert client.post(f"{API}/customers", headers=key_headers(token), json={"name": "A"}).status_code == 201
    with SessionLocal() as db:
        assert set_scope(db, prefix, "read") == 1
        db.commit()
    assert client.post(f"{API}/customers", headers=key_headers(token), json={"name": "B"}).status_code == 403
    assert client.get(f"{API}/customers", headers=key_headers(token)).status_code == 200


def test_every_route_is_covered_by_guard():
    """New routers can't bypass the guard: it is an app-level dependency."""
    from app.deps import enforce_key_scope
    from app.main import app

    assert any(d.dependency is enforce_key_scope for d in app.router.dependencies)


def test_cli_default_scope_is_reports(client, owner, capsys, monkeypatch):  # was ..._is_read: default is now least-privilege `reports`
    from scripts import create_bot_key as cli

    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--shop-id", "1"])
    assert cli.main() == 0
    assert "scope reports" in capsys.readouterr().out
    with SessionLocal() as db:
        assert db.scalars(select(ApiKey.scope)).all() == ["reports"]
    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--shop-id", "1", "--scope", "write"])
    assert cli.main() == 0 and "scope write" in capsys.readouterr().out


def test_cli_help():
    out = subprocess.run([sys.executable, "-m", "scripts.create_bot_key", "--help"], capture_output=True, text=True).stdout
    assert "--scope" in out and "--set-scope" in out and "default: reports" in out
