"""Pilot hardening 2: key scope `reports` may call ONLY GET /dashboard and GET /finance/summary."""
import re
import sys

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.db import SessionLocal, engine
from app.deps import REPORTS_ALLOWED
from app.main import app
from app.models import ApiKey
from scripts.create_bot_key import create_key, revoke_keys, set_scope
from tests.test_bot_auth import key_headers
from tests.test_flow import API, new_order, new_product, status
from tests.test_key_scope import bearer, counts, mint

DENIED = {"detail": "Key scope does not allow this endpoint"}


@pytest.fixture
def fx(client, owner):
    p = new_product(client, owner, qty="5", min_qty="10", cost="31.37")  # low stock + a cost to hide
    o = new_order(client, owner, p["id"], "1")
    assert status(client, owner, o["id"], "in_progress").status_code == 200
    return p, o


def test_allowed_set_is_exactly_what_the_bot_calls():
    # floraos-bot/app/services/panel_client.py: PanelClient.get_dashboard_summary() -> GET /dashboard, the only call.
    assert REPORTS_ALLOWED == {("GET", "/api/v1/dashboard"), ("GET", "/api/v1/finance/summary")}


@pytest.mark.parametrize("mk", [key_headers, bearer])
def test_reports_key_can_call_the_two_report_endpoints(client, fx, mk):
    token, _, _ = mint(1, "reports")
    assert client.get(f"{API}/dashboard", headers=mk(token)).status_code == 200
    assert client.get(f"{API}/finance/summary", headers=mk(token)).status_code == 200
    r = client.get(f"{API}/finance/summary", headers=mk(token), params={"date_from": "2026-01-01", "date_to": "2026-12-31"})
    assert r.status_code == 200 and r.json()["period"]["from"] == "2026-01-01"


def all_routes():
    out = []
    for r in app.routes:
        if isinstance(r, APIRoute):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                if (m, r.path) not in REPORTS_ALLOWED:
                    out.append((m, r.path))
    return out


def test_route_inventory_is_sane():
    routes = all_routes()
    assert len(routes) >= 25
    for needle in ("/api/v1/customers", "/api/v1/audit", "/api/v1/staff", "/api/v1/orders/export.csv",
                   "/api/v1/products/export.csv", "/api/v1/expenses/export.csv", "/api/v1/stock-movements", "/api/v1/auth/me"):
        assert any(p == needle for _, p in routes), needle


@pytest.mark.parametrize("mk", [key_headers, bearer])
def test_reports_key_is_denied_on_every_other_route_and_method(client, fx, mk):
    p, o = fx
    token, _, _ = mint(1, "reports")
    before = counts()
    for method, path in all_routes():
        url = re.sub(r"\{[^}]+\}", "1", path)
        r = client.request(method, url, headers=mk(token))  # no body on purpose: the guard runs before validation
        assert r.status_code == 403, (method, path, r.status_code, r.text)
        assert r.json() == DENIED, (method, path)
    # GETs named in the review, with real ids and bodies, in both styles
    for path in ("/customers", "/audit", "/staff", "/orders", f"/orders/{o['id']}", "/products", "/stock-movements",
                 "/expenses", "/auth/me", "/orders/export.csv", "/products/export.csv", "/expenses/export.csv"):
        r = client.get(f"{API}{path}", headers=mk(token))
        assert (r.status_code, r.json()) == (403, DENIED), path
    r = client.post(f"{API}/orders", headers=mk(token), json={"customer_name": "X", "items": [{"product_id": p["id"], "qty": "1"}]})
    assert (r.status_code, r.json()) == (403, DENIED)
    r = client.post(f"{API}/auth/register", headers=mk(token), json={"shop_name": "Evil", "full_name": "E", "email": "e@evil.kg", "password": "password123"})
    assert (r.status_code, r.json()) == (403, DENIED)
    assert counts() == before


def test_denial_has_same_shape_but_distinct_message_from_read_only(client, fx):
    rt, _, _ = mint(1, "read")
    pt, _, _ = mint(1, "reports")
    ro = client.post(f"{API}/customers", headers=key_headers(rt), json={"name": "A"})
    rep = client.post(f"{API}/customers", headers=key_headers(pt), json={"name": "A"})
    assert ro.status_code == rep.status_code == 403
    assert set(ro.json()) == set(rep.json()) == {"detail"}
    assert ro.json()["detail"] == "Read-only key" and rep.json()["detail"] == "Key scope does not allow this endpoint"


def test_path_variants_do_not_widen_the_scope(client, fx):
    token, _, _ = mint(1, "reports")
    h = key_headers(token)
    for path in ("/dashboard/../customers", "/dashboard%2F..%2Fcustomers", "/finance/summary/../../customers", "/Dashboard", "//customers", "/dashboard/x"):
        r = client.get(f"{API}{path}", headers=h)
        assert r.status_code in (403, 404, 405), (path, r.status_code)
        assert r.status_code != 200 or "currency" in r.text  # only an actual /dashboard answer may be 200
    assert client.head(f"{API}/dashboard", headers=h).status_code != 200


def test_dashboard_for_reports_key_has_figures_without_phones_or_costs(client, fx):
    p, o = fx
    token, _, _ = mint(1, "reports")
    full = client.get(f"{API}/dashboard", headers=fx_owner(client)).json()
    rep = client.get(f"{API}/dashboard", headers=key_headers(token)).json()
    assert full["recent_orders"] and full["recent_orders"][0]["customer"]["phone"]
    assert full["low_stock"][0]["cost_price"] is not None
    assert set(rep) == set(full)
    assert rep["recent_orders"] == []
    assert rep["low_stock"] and all(x["cost_price"] is None for x in rep["low_stock"])
    for k in ("currency", "today", "month", "orders_by_status", "revenue_last_14_days"):
        assert rep[k] == full[k], k
    # every field the bot's DashboardSummary parses is present
    for period in ("today", "month"):
        assert {"revenue", "profit", "orders_completed", "receivables"} <= set(rep[period])
    assert {"name", "unit", "stock_qty"} <= set(rep["low_stock"][0])
    assert "+996555000111" not in str(rep) and "31.37" not in str(rep)


def fx_owner(client):
    r = client.post(f"{API}/auth/login", json={"email": "owner@a.kg", "password": "password123"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_jwt_owner_dashboard_unchanged(client, fx, owner):
    d = client.get(f"{API}/dashboard", headers=owner).json()
    assert d["recent_orders"] and d["low_stock"][0]["cost_price"] is not None


def test_reports_key_stays_tenant_scoped(client, owner, other_owner):
    pb = new_product(client, other_owner, name="Rose B")
    ob = new_order(client, other_owner, pb["id"], "1")
    status(client, other_owner, ob["id"], "in_progress")
    token, _, _ = mint(1, "reports")
    d = client.get(f"{API}/dashboard", headers=key_headers(token)).json()
    assert sum(d["orders_by_status"].values()) == 0  # shop A has no orders; B's order is invisible


def test_revoked_and_bad_reports_keys_are_401_not_403(client, fx):
    token, _, prefix = mint(1, "reports")
    assert client.get(f"{API}/dashboard", headers={"X-API-Key": "fos_nonsense"}).status_code == 401
    with SessionLocal() as db:
        revoke_keys(db, prefix)
        db.commit()
    r = client.get(f"{API}/dashboard", headers=key_headers(token))
    assert r.status_code == 401 and r.json()["detail"] == "Not authenticated"
    assert client.post(f"{API}/customers", headers=key_headers(token), json={"name": "A"}).status_code == 401


def test_set_scope_to_and_from_reports(client, fx):
    token, _, prefix = mint(1, "read")
    assert client.get(f"{API}/customers", headers=key_headers(token)).status_code == 200
    with SessionLocal() as db:
        assert set_scope(db, prefix, "reports") == 1
        db.commit()
    assert client.get(f"{API}/customers", headers=key_headers(token)).status_code == 403
    assert client.get(f"{API}/dashboard", headers=key_headers(token)).status_code == 200
    with SessionLocal() as db:
        assert set_scope(db, prefix, "read") == 1
        db.commit()
    assert client.get(f"{API}/customers", headers=key_headers(token)).status_code == 200


def test_unknown_scope_value_fails_closed(client, fx):
    token, kid, _ = mint(1, "read")
    with engine.begin() as c:
        c.execute(text("ALTER TABLE api_keys DROP CONSTRAINT ck_api_keys_scope"))
        c.execute(text("UPDATE api_keys SET scope = 'admin' WHERE id = :i"), {"i": kid})
    try:
        for path in ("/dashboard", "/customers", "/finance/summary"):
            r = client.get(f"{API}{path}", headers=key_headers(token))
            assert (r.status_code, r.json()) == (403, DENIED), path
        assert client.post(f"{API}/customers", headers=key_headers(token), json={"name": "A"}).json() == {"detail": "Read-only key"}
    finally:
        with engine.begin() as c:
            c.execute(text("UPDATE api_keys SET scope = 'read' WHERE id = :i"), {"i": kid})
            c.execute(text("ALTER TABLE api_keys ADD CONSTRAINT ck_api_keys_scope CHECK (scope IN ('read', 'write', 'reports'))"))


def test_db_constraint_accepts_reports_and_rejects_others(client, owner):
    mint(1, "reports")
    with engine.connect() as c:
        assert c.execute(text("SELECT scope FROM api_keys")).scalars().all() == ["reports"]
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text("UPDATE api_keys SET scope = 'admin'"))
    with pytest.raises(ValueError):
        with SessionLocal() as db:
            create_key(db, 1, "bad", "reporting")


def test_cli_scope_reports_and_set_scope(client, owner, capsys, monkeypatch):
    from scripts import create_bot_key as cli

    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--shop-id", "1", "--scope", "reports"])
    assert cli.main() == 0 and "scope reports" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--shop-id", "1", "--scope", "write"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    prefix = re.search(r"prefix (\S+),", out).group(1)
    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--set-scope", prefix, "reports"])
    assert cli.main() == 0 and "Set scope 'reports' on 1 key(s)" in capsys.readouterr().out
    with SessionLocal() as db:
        assert sorted(db.scalars(select(ApiKey.scope)).all()) == ["reports", "reports"]
    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--set-scope", prefix, "admin"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    monkeypatch.setattr(sys, "argv", ["create_bot_key", "--shop-id", "1", "--scope", "admin"])
    with pytest.raises(SystemExit):
        cli.main()
