"""Real parallelism against PostgreSQL: threads + a Barrier + one TestClient (own DB session) per request.

The HTTP-level race is narrowed by the shop-row lock in `_next_number`, so some tests also take that
lock (and the fast-path lookup) out of the picture to drive the in-flight unique-index wait and the
'claim lost' branch for real. Every test asserts invariants (never interleavings), so it is not
timing-dependent; each is repeated over several rounds.
"""
import itertools
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import SessionLocal
from app.main import app
from app.models import AuditLog, Customer, Order, OrderItem
from app.services import idempotency
from app.services import orders as svc
from tests.test_bot_auth import key_headers
from tests.test_flow import API, D, new_product, status
from tests.test_idempotency import KEY, cart, idem_h, n_create_audits, n_orders, stock
from tests.test_key_scope import mint

N = 10
ROUNDS = range(3)


def fire(bodies, headers, keys):
    """Send len(bodies) POST /orders at the same instant; returns [(status, json, headers)]."""
    n = len(bodies)
    barrier = threading.Barrier(n)

    def one(i):
        c = TestClient(app)
        h = headers[i] if isinstance(headers, list) else headers
        k = keys[i] if isinstance(keys, list) else keys
        barrier.wait(timeout=30)
        r = c.post(f"{API}/orders", headers=idem_h(h, k) if k else h, json=bodies[i])
        return r.status_code, r.json(), dict(r.headers)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(one, range(n)))


def assert_single_order(results, n=N):
    codes = Counter(r[0] for r in results)
    assert not [c for c in codes if c >= 500], codes
    assert codes == {201: 1, 200: n - 1}, codes
    ids = {r[1]["id"] for r in results}
    assert len(ids) == 1
    assert {r[1]["number"] for r in results} == {1}
    assert sum(1 for r in results if r[2].get("idempotent-replay") == "true") == n - 1
    assert len({str(r[1]) for r in results}) == 1  # every caller got the identical confirmation
    return ids.pop()


@pytest.fixture
def p(client, owner):
    return new_product(client, owner, qty="100")


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_identical_requests_single_order(client, owner, p, round_):
    results = fire([cart(p["id"])] * N, owner, KEY)
    oid = assert_single_order(results)
    assert n_orders() == 1 and n_create_audits() == 1
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(OrderItem).where(OrderItem.order_id == oid)) == 1
        assert db.scalar(select(func.count()).select_from(Customer)) == 1  # losers left no customer behind


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_identical_requests_with_write_key(client, owner, p, round_):
    token, _, _ = mint(1, "write")  # also exercises the api_keys.last_used_at write
    results = fire([cart(p["id"])] * N, key_headers(token), KEY)
    assert_single_order(results)
    assert n_orders() == 1 and n_create_audits() == 1


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_same_key_different_cart(client, owner, p, round_):
    a, b = cart(p["id"], "3"), cart(p["id"], "4")
    results = fire([a, b] * (N // 2), owner, KEY)
    codes = Counter(r[0] for r in results)
    assert codes[201] == 1 and not [c for c in codes if c >= 500], codes
    assert set(codes) <= {201, 200, 409} and codes[409] >= 1
    winner = next(r for r in results if r[0] == 201)[1]
    winning_qty = winner["items"][0]["qty"]
    for code, body, hdr in results:
        if code == 200:
            assert body["id"] == winner["id"] and body["items"][0]["qty"] == winning_qty
        if code == 409:
            assert body["code"] == "idempotency_conflict" and body["meta"]["order_id"] == winner["id"]
    assert codes[201] + codes[200] + codes[409] == N
    assert n_orders() == 1
    with SessionLocal() as db:
        o = db.scalars(select(Order)).one()
        assert [str(i.qty) for i in o.items] == [str(D(winning_qty).quantize(D("0.001")))]
    assert n_create_audits() == 1


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_distinct_keys_do_not_interfere(client, owner, p, round_):
    keys = [f"tg:-100:{i + 1}" for i in range(N)]
    results = fire([cart(p["id"])] * N, owner, keys)
    assert {r[0] for r in results} == {201}
    assert sorted(r[1]["number"] for r in results) == list(range(1, N + 1))  # numbering lock intact, no gaps
    assert n_orders() == N and len({r[1]["id"] for r in results}) == N


# ---------- take the incidental serialisation out of the picture ----------
@pytest.fixture
def no_shop_lock(monkeypatch):
    """Per-shop numbers from an unlocked counter: requests no longer queue on the shop row, so the
    losers really block on the in-flight unique-index entry (design 5.3)."""
    counter = itertools.count(1000)
    guard = threading.Lock()

    def number(db, shop_id):
        with guard:
            return next(counter)

    monkeypatch.setattr(svc, "_next_number", number)


@pytest.fixture
def no_fast_path(monkeypatch):
    """Every request misses the fast-path lookup once, so every request goes through the claim."""
    seen = threading.local()
    real = idempotency.find

    def find(db, shop_id, key):
        if not getattr(seen, "missed", False):
            seen.missed = True
            return None
        return real(db, shop_id, key)

    # a fresh thread-local per request: TestClient runs each request on a new worker thread
    monkeypatch.setattr(idempotency, "find", find)


@pytest.fixture
def claim_log(monkeypatch):
    """Records every claim outcome: True = won, False = lost (empty result)."""
    log = []
    real = idempotency.claim

    def claim(db, **kw):
        out = real(db, **kw)
        log.append(out is not None)
        return out

    monkeypatch.setattr(idempotency, "claim", claim)
    return log


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_identical_claims_without_shop_lock(client, owner, p, no_shop_lock, no_fast_path, claim_log, round_):
    results = fire([cart(p["id"])] * N, owner, KEY)
    codes = Counter(r[0] for r in results)
    assert codes == {201: 1, 200: N - 1}, codes
    # every request really went through the claim: one won, the other nine LOST and were handled
    assert Counter(claim_log) == {True: 1, False: N - 1}, claim_log
    assert len({r[1]["id"] for r in results}) == 1
    assert n_orders() == 1 and n_create_audits() == 1
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Customer)) == 1


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_different_carts_without_shop_lock(client, owner, p, no_shop_lock, no_fast_path, claim_log, round_):
    results = fire([cart(p["id"], "3"), cart(p["id"], "4")] * (N // 2), owner, KEY)
    assert Counter(claim_log) == {True: 1, False: N - 1}, claim_log
    codes = Counter(r[0] for r in results)
    assert codes[201] == 1 and codes[409] >= 1 and not [c for c in codes if c >= 500], codes
    assert n_orders() == 1 and n_create_audits() == 1


@pytest.mark.parametrize("round_", ROUNDS)
def test_parallel_claims_where_winner_fails_then_retry_succeeds(client, owner, p, no_shop_lock, round_):
    """Winner fails after its claim (unknown florist): the claim rolls back, no row, key not burned."""
    bad = {**cart(p["id"]), "florist_id": 424242}
    results = fire([bad] * N, owner, KEY)
    codes = Counter(r[0] for r in results)
    assert set(codes) == {422} and n_orders() == 0, codes  # every loser became a winner and failed cleanly
    ok = fire([cart(p["id"])] * 4, owner, KEY)
    assert Counter(r[0] for r in ok) == {201: 1, 200: 3} and n_orders() == 1


# ---------- acceptance: "three clicks" ----------
def test_three_clicks_sequential(client, owner, p):
    attempts = [client.post(f"{API}/orders", headers=idem_h(owner), json=cart(p["id"])) for _ in range(3)]
    assert [a.status_code for a in attempts] == [201, 200, 200]
    assert len({a.json()["id"] for a in attempts}) == 1 and len({str(a.json()) for a in attempts}) == 1
    oid = attempts[0].json()["id"]
    assert n_orders() == 1 and stock(client, owner) == 100
    assert status(client, owner, oid, "in_progress").status_code == 200
    assert stock(client, owner) == 97  # deducted once, later
    assert client.post(f"{API}/orders", headers=idem_h(owner), json=cart(p["id"])).status_code == 200
    assert stock(client, owner) == 97


@pytest.mark.parametrize("round_", ROUNDS)
def test_three_clicks_parallel(client, owner, p, round_):
    results = fire([cart(p["id"])] * 3, owner, KEY)
    oid = assert_single_order(results, 3)
    assert n_orders() == 1 and stock(client, owner) == 100
    assert status(client, owner, oid, "in_progress").status_code == 200
    assert stock(client, owner) == 97
    summary_before = client.get(f"{API}/finance/summary", headers=owner).json()
    assert fire([cart(p["id"])] * 3, owner, KEY)[0][0] == 200
    assert client.get(f"{API}/finance/summary", headers=owner).json() == summary_before
    assert stock(client, owner) == 97 and n_orders() == 1


def test_replays_in_flight_while_status_changes_do_not_double_deduct(client, owner, p):
    """Replays hammer the endpoint while the order is advanced and completed: stock/revenue stay single."""
    oid = client.post(f"{API}/orders", headers=idem_h(owner), json=cart(p["id"])).json()["id"]
    stop = threading.Event()
    bad = []

    def hammer():
        c = TestClient(app)
        while not stop.is_set():
            r = c.post(f"{API}/orders", headers=idem_h(owner), json=cart(p["id"]))
            if r.status_code != 200 or r.json()["id"] != oid:
                bad.append((r.status_code, r.text))

    threads = [threading.Thread(target=hammer) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for s in ("in_progress", "ready", "completed"):
            assert status(client, owner, oid, s).status_code == 200
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert not bad, bad[:3]
    s = client.get(f"{API}/finance/summary", headers=owner).json()
    assert s["orders_completed"] == 1 and D(s["revenue"]) == D("270") and stock(client, owner) == 97
    assert n_orders() == 1
