"""Idempotent order creation through the HTTP API (sequential cases; races are in test_idempotency_concurrency.py)."""
import threading
import time
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from app.db import SessionLocal, engine
from app.models import AuditLog, Customer, Order, OrderItem, Payment, StockMovement
from app.services import idempotency
from tests.conftest import register
from tests.test_bot_auth import key_headers
from tests.test_flow import API, D, new_product, status
from tests.test_key_scope import mint

KEY = "tg:-1001234567890:4567"


def idem_h(h, key=KEY):
    return {**h, "Idempotency-Key": key}


def cart(product_id, qty="3", **extra):
    return {"customer_name": "Айгуль", "customer_phone": "+996555000111", "items": [{"product_id": product_id, "qty": qty}], **extra}


def post(client, h, body, key=KEY):
    return client.post(f"{API}/orders", headers=idem_h(h, key) if key else h, json=body)


def n_orders(shop_id=None):
    with SessionLocal() as db:
        stmt = select(func.count()).select_from(Order)
        if shop_id is not None:
            stmt = stmt.where(Order.shop_id == shop_id)
        return db.scalar(stmt)


def n_create_audits():
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.entity == "order", AuditLog.action == "create"))


def stock(client, h):
    return D(client.get(f"{API}/products", headers=h).json()["items"][0]["stock_qty"])


@pytest.fixture
def p(client, owner):
    return new_product(client, owner, qty="100")


# ---------- basic contract ----------
def test_new_key_201_then_replay_200(client, owner, p):
    r1 = post(client, owner, cart(p["id"]))
    assert r1.status_code == 201 and "Idempotent-Replay" not in r1.headers
    assert r1.json()["external_ref"] == KEY
    r2 = post(client, owner, cart(p["id"]))
    assert r2.status_code == 200 and r2.headers["Idempotent-Replay"] == "true"
    assert r2.json() == r1.json()
    assert n_orders() == 1 and n_create_audits() == 1  # no audit row on replay
    with SessionLocal() as db:
        o = db.scalars(select(Order)).one()
        assert o.external_ref == KEY and o.request_fingerprint.startswith("v1:") and o.status.value == "new"
        assert o.stock_deducted is False and o.created_by is not None
        assert db.scalar(select(func.count()).select_from(Payment)) == 0  # default 5: no payments at creation


def test_replay_ignores_item_order_and_whitespace(client, owner, p):
    q = new_product(client, owner, name="Тюльпан")
    a = {"customer_name": "Айгуль", "items": [{"product_id": p["id"], "qty": "1"}, {"product_id": q["id"], "qty": "2"}]}
    b = {"customer_name": "Айгуль ", "items": [{"product_id": q["id"], "qty": "2.000"}, {"product_id": p["id"], "qty": "1"}]}
    r1 = post(client, owner, a)
    r2 = post(client, owner, b)
    assert (r1.status_code, r2.status_code) == (201, 200) and r1.json()["id"] == r2.json()["id"]
    assert [i["product_id"] for i in r2.json()["items"]] == [p["id"], q["id"]]  # the ORIGINAL line order


def test_no_header_means_no_dedupe(client, owner, p):
    r1 = client.post(f"{API}/orders", headers=owner, json=cart(p["id"]))
    r2 = client.post(f"{API}/orders", headers=owner, json=cart(p["id"]))
    assert (r1.status_code, r2.status_code) == (201, 201) and r1.json()["id"] != r2.json()["id"]
    assert [r1.json()["number"], r2.json()["number"]] == [1, 2]
    with SessionLocal() as db:
        assert db.scalars(select(Order.external_ref)).all() == [None, None]
        assert db.scalars(select(Order.request_fingerprint)).all() == [None, None]
    assert r1.json()["external_ref"] is None


def test_conflict_same_key_different_cart_sequential(client, owner, p):
    first = post(client, owner, cart(p["id"], "3"))
    r = post(client, owner, cart(p["id"], "4"))
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "idempotency_conflict" and body["meta"] == {"order_id": first.json()["id"], "number": first.json()["number"]}
    assert "detail" in body and "Idempotent-Replay" not in r.headers
    assert n_orders() == 1 and n_create_audits() == 1
    now = client.get(f"{API}/orders/{first.json()['id']}", headers=owner).json()
    assert now["items"] == first.json()["items"] and now["total"] == first.json()["total"]


def test_error_shape_additive(client, owner, p):
    r404 = post(client, owner, cart(999999), key="tg:1:1")
    assert r404.status_code == 404 and r404.json() == {"detail": "Product 999999 not found"}
    assert client.get(f"{API}/orders/424242", headers=owner).json() == {"detail": "Order not found"}
    token, _, _ = mint(1, "read")
    r403 = client.post(f"{API}/orders", headers={**key_headers(token), "Idempotency-Key": KEY}, json=cart(p["id"]))
    assert r403.status_code == 403 and r403.json() == {"detail": "Read-only key"}
    # an existing 409 (insufficient stock) keeps exactly {"detail": ...}
    o = post(client, owner, cart(p["id"], "1000"), key=None).json()
    r409 = status(client, owner, o["id"], "in_progress")
    assert r409.status_code == 409 and set(r409.json()) == {"detail"}
    post(client, owner, cart(p["id"]))
    conflict = post(client, owner, cart(p["id"], "4"))
    assert set(conflict.json()) == {"detail", "code", "meta"}


def test_long_delay_still_same_order(client, owner, p):
    r1 = post(client, owner, cart(p["id"]))
    with engine.begin() as c:
        c.execute(text("UPDATE orders SET created_at = now() - interval '30 days'"))
    r2 = post(client, owner, cart(p["id"]))
    assert r2.status_code == 200 and r2.json()["id"] == r1.json()["id"] and n_orders() == 1


def test_replay_returns_current_state(client, owner, p):
    o = post(client, owner, cart(p["id"])).json()
    status(client, owner, o["id"], "in_progress")
    assert client.post(f"{API}/orders/{o['id']}/payments", headers=owner, json={"amount": "50", "method": "cash"}).status_code == 201
    r = post(client, owner, cart(p["id"]))
    assert r.status_code == 200 and r.json()["status"] == "in_progress" and D(r.json()["paid"]) == 50
    assert len(r.json()["payments"]) == 1


def test_numbers_unaffected_by_replays(client, owner, p):
    assert post(client, owner, cart(p["id"]), key="tg:1:1").json()["number"] == 1
    for _ in range(3):
        assert post(client, owner, cart(p["id"]), key="tg:1:1").status_code == 200
    assert post(client, owner, cart(p["id"], "4"), key="tg:1:1").status_code == 409
    assert post(client, owner, cart(p["id"]), key="tg:1:2").json()["number"] == 2  # replays/conflicts took no number
    assert client.post(f"{API}/orders", headers=owner, json=cart(p["id"])).json()["number"] == 3


# ---------- status of the existing order does not matter ----------
@pytest.mark.parametrize("path", [["cancelled"], ["in_progress", "ready", "completed"], ["in_progress", "cancelled"]])
def test_key_reuse_after_cancel_or_complete_returns_that_order(client, owner, p, path):
    o = post(client, owner, cart(p["id"])).json()
    for s in path:
        assert status(client, owner, o["id"], s).status_code == 200
    r = post(client, owner, cart(p["id"]))
    assert r.status_code == 200 and r.headers["Idempotent-Replay"] == "true"
    assert r.json()["id"] == o["id"] and r.json()["status"] == path[-1]
    assert n_orders() == 1
    # the key is not freed even by a different cart: still a conflict, never a second order
    assert post(client, owner, cart(p["id"], "9")).status_code == 409
    assert n_orders() == 1


# ---------- invalid keys ----------
@pytest.mark.parametrize(
    "key",
    ["", "x", "tg:100:", "tg:-:5", "tg:-100:007", "tg:1:2\n", "tg:١٢:3", "x" * 200, "TG:1:2", "tg:1:2 "],
)
def test_invalid_keys_422(client, owner, p, key):
    wire = key if key.isascii() else key.encode("utf-8")  # non-ASCII goes over the wire as raw bytes
    r = client.post(f"{API}/orders", headers={**owner, "Idempotency-Key": wire}, json=cart(p["id"]))
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "invalid_idempotency_key"
    assert n_orders() == 0


@pytest.mark.parametrize("key", ["tg:123:1", "tg:-1001234567890:4567"])
def test_valid_keys_accepted(client, owner, p, key):
    assert post(client, owner, cart(p["id"]), key=key).status_code == 201


def test_invalid_key_checked_after_auth(client, p):
    r = client.post(f"{API}/orders", headers={"Idempotency-Key": "bad"}, json={"items": [{"name": "x", "qty": "1"}]})
    assert r.status_code == 401


# ---------- failure handling ----------
def test_failed_create_does_not_burn_key(client, owner, p):
    r = post(client, owner, cart(999999))
    assert r.status_code == 404 and n_orders() == 0
    r = post(client, owner, {**cart(p["id"]), "florist_id": 424242})
    assert r.status_code == 422 and n_orders() == 0
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Customer)) == 0  # customer insert rolled back too
    ok = post(client, owner, cart(p["id"]))
    assert ok.status_code == 201 and n_orders() == 1 and n_create_audits() == 1


def test_discount_exceeding_total_rolls_back_claim(client, owner, p):
    r = post(client, owner, cart(p["id"], discount="100000"))
    assert r.status_code == 422 and n_orders() == 0
    assert post(client, owner, cart(p["id"])).status_code == 201


# ---------- tenancy ----------
def test_cross_shop_key_independent_and_invisible(client, owner, other_owner):
    pa = new_product(client, owner, name="A")
    pb = new_product(client, other_owner, name="B")
    ra = post(client, owner, cart(pa["id"]))
    rb = post(client, other_owner, cart(pb["id"]))
    assert (ra.status_code, rb.status_code) == (201, 201) and ra.json()["id"] != rb.json()["id"]
    assert n_orders(1) == 1 and n_orders(2) == 1
    # B cannot see A's order, and replaying A's key with B's JWT replays B's own order only
    assert client.get(f"{API}/orders/{ra.json()['id']}", headers=other_owner).status_code == 404
    again = post(client, other_owner, cart(pb["id"]))
    assert again.status_code == 200 and again.json()["id"] == rb.json()["id"]
    # same key, A's cart in B's shop (product of A is unknown there): 409 or 404, never A's order
    foreign = post(client, other_owner, cart(pa["id"]))
    assert foreign.status_code == 409 and foreign.json()["meta"]["order_id"] == rb.json()["id"]
    assert n_orders() == 2


def test_key_of_another_shop_cannot_replay_or_see_the_order(client, owner, other_owner):
    pa = new_product(client, owner, name="A")
    ra = post(client, owner, cart(pa["id"]))
    token_b, _, _ = mint(2, "write")
    h = key_headers(token_b)
    assert client.get(f"{API}/orders/{ra.json()['id']}", headers=h).status_code == 404
    # shop B has no product with A's id: the same key creates nothing in A, and fails on the product
    r = post(client, h, cart(pa["id"]))
    assert r.status_code == 404 and n_orders() == 1


# ---------- auth / scope ----------
def test_read_only_key_still_403_with_header(client, owner, p):
    token, _, _ = mint(1, "read")
    before = n_orders()
    for key in (KEY, "bad key", ""):
        r = client.post(f"{API}/orders", headers={**key_headers(token), "Idempotency-Key": key}, json=cart(p["id"]))
        assert r.status_code == 403 and r.json() == {"detail": "Read-only key"}
    assert n_orders() == before == 0


def test_write_key_and_jwt_share_the_key_namespace_per_shop(client, owner, p):
    token, _, _ = mint(1, "write")
    r1 = post(client, key_headers(token), cart(p["id"]))
    r2 = post(client, owner, cart(p["id"]))  # JWT, same shop, same key
    assert (r1.status_code, r2.status_code) == (201, 200) and r1.json()["id"] == r2.json()["id"]
    assert n_orders() == 1


# ---------- stock and money ----------
def test_replay_does_not_double_deduct_stock_or_revenue(client, owner, p):
    o = post(client, owner, cart(p["id"], "3")).json()
    replay = post(client, owner, cart(p["id"], "3"))
    assert replay.status_code == 200 and replay.json()["id"] == o["id"]
    assert stock(client, owner) == 100  # creation touches no stock

    assert status(client, owner, o["id"], "in_progress").status_code == 200
    assert stock(client, owner) == 97
    # the replay's order is the SAME order: advancing it again is rejected, not a second deduction
    again = status(client, owner, replay.json()["id"], "in_progress")
    assert again.status_code == 409
    assert post(client, owner, cart(p["id"], "3")).status_code == 200
    assert stock(client, owner) == 97
    with SessionLocal() as db:
        moves = db.scalars(select(StockMovement).where(StockMovement.order_id == o["id"])).all()
        assert len(moves) == 1 and moves[0].qty_delta == Decimal("-3")
        assert db.scalars(select(OrderItem.unit_cost)).one() == Decimal("30.00")  # one cost snapshot

    for s in ("ready", "completed"):
        assert status(client, owner, o["id"], s).status_code == 200
    summary = client.get(f"{API}/finance/summary", headers=owner).json()
    for _ in range(3):
        assert post(client, owner, cart(p["id"], "3")).status_code == 200
    after = client.get(f"{API}/finance/summary", headers=owner).json()
    assert after == summary
    assert after["orders_completed"] == 1 and D(after["revenue"]) == D("270")  # 3 x 90, counted once
    assert stock(client, owner) == 97 and n_orders() == 1


def test_cancel_after_replay_returns_stock_once(client, owner, p):
    o = post(client, owner, cart(p["id"], "3")).json()
    status(client, owner, o["id"], "in_progress")
    post(client, owner, cart(p["id"], "3"))
    assert status(client, owner, o["id"], "cancelled").status_code == 200
    assert stock(client, owner) == 100


# ---------- database level ----------
def test_db_rejects_ref_without_fingerprint(owner):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError) as e:
        with engine.begin() as c:
            c.execute(text("INSERT INTO orders (shop_id, number, status, external_ref) VALUES (1, 1, 'new', 'tg:1:1')"))
    assert "ck_order_ref_fingerprint" in str(e.value)
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text("INSERT INTO orders (shop_id, number, status, request_fingerprint) VALUES (1, 1, 'new', 'v1:x')"))


def test_db_unique_per_shop_and_many_nulls_allowed(client, owner, other_owner):
    ins = "INSERT INTO orders (shop_id, number, status, external_ref, request_fingerprint) VALUES (:s, :n, 'new', :r, :f)"
    from sqlalchemy.exc import IntegrityError

    with engine.begin() as c:
        c.execute(text(ins), {"s": 1, "n": 1, "r": "tg:1:1", "f": "v1:a"})
        c.execute(text(ins), {"s": 2, "n": 1, "r": "tg:1:1", "f": "v1:a"})  # other shop: fine
        for n in (2, 3, 4):  # many NULL/NULL rows
            c.execute(text(ins), {"s": 1, "n": n, "r": None, "f": None})
    with pytest.raises(IntegrityError) as e:
        with engine.begin() as c:
            c.execute(text(ins), {"s": 1, "n": 9, "r": "tg:1:1", "f": "v1:b"})
    assert "uq_order_shop_external_ref" in str(e.value)


def test_isolation_level_is_read_committed():
    # The idempotent path is only correct under READ COMMITTED (design 5.3): REPEATABLE READ turns
    # a losing claim into a serialization failure (500). Guard against someone changing it.
    assert engine.get_execution_options().get("isolation_level") is None  # nobody overrode the default
    with SessionLocal() as db:
        assert db.scalar(text("SHOW transaction_isolation")) == "read committed"


# ---------- deterministic loser paths ----------
def test_loser_path_when_fast_path_misses(client, owner, p, monkeypatch):
    """Force the 'claim lost' branch every run: the fast-path lookup misses once although the row is committed."""
    first = post(client, owner, cart(p["id"]))
    real = idempotency.find
    calls = []

    def flaky(db, shop_id, key):
        calls.append(1)
        return None if len(calls) == 1 else real(db, shop_id, key)

    monkeypatch.setattr(idempotency, "find", flaky)
    r = post(client, owner, cart(p["id"]))
    assert r.status_code == 200 and r.json()["id"] == first.json()["id"]
    assert len(calls) == 2  # miss, claim returned nothing, loop, found: no exception, no 500
    assert n_orders() == 1 and n_create_audits() == 1

    calls.clear()
    c = post(client, owner, cart(p["id"], "7"))  # loser with a different cart
    assert c.status_code == 409 and c.json()["code"] == "idempotency_conflict" and len(calls) == 2
    assert n_orders() == 1


def test_loser_reads_winner_row_in_same_transaction(client, owner, p):
    """The loser's claim returns nothing and the SAME transaction then reads the winner's row
    (no 'current transaction is aborted'). Drives the service layer directly with one session."""
    from app.models import User
    from app.schemas import OrderCreate
    from app.services import orders as svc

    first = post(client, owner, cart(p["id"])).json()
    body = OrderCreate(**cart(p["id"]))
    idem = idempotency.parse(KEY, body)
    with SessionLocal() as db:
        user = db.scalars(select(User)).first()
        number = svc._next_number(db, user.shop_id)
        assert idempotency.claim(db, shop_id=user.shop_id, number=number, created_by=user.id, idem=idem) is None
        row = idempotency.find(db, user.shop_id, KEY)  # same transaction, still usable
        assert row is not None and row.id == first["id"] and len(row.items) == 1
        assert db.scalar(text("SELECT 1")) == 1
        db.rollback()


def test_claim_retry_exhausted_gives_409_idempotency_retry(client, owner, p, monkeypatch):
    monkeypatch.setattr(idempotency, "find", lambda db, s, k: None)
    monkeypatch.setattr(idempotency, "claim", lambda db, **kw: None)
    r = post(client, owner, cart(p["id"]))
    assert r.status_code == 409 and r.json()["code"] == "idempotency_retry" and n_orders() == 0


# ---------- the unique index really waits for an in-flight claim ----------
CLAIM_SQL = text(
    "INSERT INTO orders (shop_id, number, status, external_ref, request_fingerprint) "
    "VALUES (1, :n, 'new', 'tg:5:5', 'v1:x') "
    "ON CONFLICT (shop_id, external_ref) WHERE external_ref IS NOT NULL DO NOTHING RETURNING id"
)


@pytest.mark.parametrize("winner_commits", [True, False])
def test_unique_index_inflight_wait_raw_sql(owner, winner_commits):
    a = engine.connect()
    b = engine.connect()
    out = {}
    try:
        first = a.execute(CLAIM_SQL, {"n": 1}).scalar_one_or_none()
        assert first is not None  # A claimed the key, uncommitted

        def run_b():
            out["row"] = b.execute(CLAIM_SQL, {"n": 2}).scalar_one_or_none()
            out["done"] = time.monotonic()

        t0 = time.monotonic()
        t = threading.Thread(target=run_b)
        t.start()
        t.join(0.5)
        assert t.is_alive(), "B must block on A's in-flight claim"
        (a.commit if winner_commits else a.rollback)()
        t.join(10)
        assert not t.is_alive() and out["done"] - t0 >= 0.5
        b.commit()
        if winner_commits:
            assert out["row"] is None  # conflict is an empty result, not an error
        else:
            assert out["row"] is not None  # the loser became the winner
    finally:
        a.close()
        b.close()
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Order).where(Order.external_ref == "tg:5:5")) == 1
