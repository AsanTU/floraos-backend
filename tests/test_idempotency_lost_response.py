"""Lost-response tests with REAL faults over a real TCP connection (no 'just call the endpoint twice').

A real uvicorn server runs the real app in a background thread. The client is a real httpx client.
Three genuine faults:
  1. delayed reply + client timeout: the server commits, then holds the response longer than the
     client's timeout; the client gives up (httpx.ReadTimeout) and retries with the same key.
  2. fault-injecting TCP proxy: the server commits and answers, the proxy swallows the answer and
     drops the connection; the client sees a connection error and retries with the same key.
  3. timeout while the server is still working (before commit): the retry arrives while the first
     request is in flight and must wait for it, then get the same order.
Each test checks that the order was really committed while the client had no response.
"""
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from sqlalchemy import func, select

from app.db import SessionLocal
from app.main import app
from app.models import AuditLog, Order
from app.services import orders as svc
from tests.test_flow import API, new_product
from tests.test_idempotency import KEY, cart, n_orders

ORDERS_PATH = "/api/v1/orders"


class DelayResponse:
    """Pure ASGI wrapper: holds `http.response.start` of the first POST /orders for `delay` seconds.
    FastAPI runs the dependency exit (the DB commit) before the response is sent, so the order is
    already committed while the response is being held."""

    def __init__(self, inner):
        self.inner = inner
        self.delay = 0.0
        self.delayed = 0
        self.responses = []  # (status) of every POST /orders the SERVER produced

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != ORDERS_PATH:
            return await self.inner(scope, receive, send)

        async def delayed_send(message):
            if message["type"] == "http.response.start":
                self.responses.append(message["status"])
                if self.delay:
                    import asyncio

                    self.delayed += 1
                    d, self.delay = self.delay, 0.0  # fault only the first reply
                    await asyncio.sleep(d)
            await send(message)

        await self.inner(scope, receive, delayed_send)


@pytest.fixture(scope="module")
def server():
    wrapper = DelayResponse(app)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(wrapper, host="127.0.0.1", port=port, log_level="warning", lifespan="off", ws="none"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert srv.started, "uvicorn did not start"
    yield wrapper, port
    srv.should_exit = True
    t.join(10)


class DropResponseProxy:
    """TCP proxy in front of the server. In fault mode it forwards the request, waits until the
    server has ANSWERED, remembers that answer, and closes the client connection without relaying it."""

    def __init__(self, upstream_port):
        self.upstream = upstream_port
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.drop_next = 0
        self.swallowed = []  # first bytes of every answer that was dropped
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop:
            try:
                c, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    @staticmethod
    def _pipe(src, dst):
        try:
            while (data := src.recv(65536)):
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _handle(self, client):
        up = socket.create_connection(("127.0.0.1", self.upstream))
        threading.Thread(target=self._pipe, args=(client, up), daemon=True).start()
        if self.drop_next:
            self.drop_next -= 1
            first = up.recv(65536)  # blocks until the server has finished and answered
            self.swallowed.append(first)
            client.close()  # the response is lost; the client never sees a byte
            up.close()
        else:
            self._pipe(up, client)

    def close(self):
        self._stop = True
        self.listener.close()


@pytest.fixture
def proxy(server):
    px = DropResponseProxy(server[1])
    yield px
    px.close()


@pytest.fixture
def p(client, owner):
    return new_product(client, owner, qty="100")


def order_rows():
    with SessionLocal() as db:
        return db.scalars(select(Order)).all()


def audit_creates():
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.entity == "order", AuditLog.action == "create"))


def hdrs(owner):
    return {**owner, "Idempotency-Key": KEY, "Connection": "close"}


def test_lost_response_client_timeout_then_retry_same_key(client, owner, p, server):
    wrapper, port = server
    wrapper.delay, wrapper.delayed, wrapper.responses = 2.0, 0, []
    url = f"http://127.0.0.1:{port}{ORDERS_PATH}"

    t0 = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(url, headers=hdrs(owner), json=cart(p["id"]), timeout=0.6)
    assert time.monotonic() - t0 < 1.9  # the client gave up BEFORE the server's reply was released

    # The server has already committed: the order exists although the client got no response.
    rows = order_rows()
    assert len(rows) == 1 and rows[0].external_ref == KEY
    assert wrapper.delayed == 1
    committed_id = rows[0].id

    # Retry with the SAME key (the reply of the first attempt is still being held / is lost).
    r = httpx.post(url, headers=hdrs(owner), json=cart(p["id"]), timeout=10)
    assert r.status_code == 200 and r.headers["Idempotent-Replay"] == "true"
    assert r.json()["id"] == committed_id
    time.sleep(1.6)  # let the held first reply drain so the server is quiet before cleanup
    assert len(order_rows()) == 1 and audit_creates() == 1
    assert 201 in wrapper.responses and 200 in wrapper.responses  # the server really produced both answers


def test_lost_response_proxy_drops_answer_after_commit(client, owner, p, server, proxy):
    wrapper, _ = server
    wrapper.delay, wrapper.responses = 0.0, []
    url = f"http://127.0.0.1:{proxy.port}{ORDERS_PATH}"
    proxy.drop_next = 1

    with pytest.raises(httpx.TransportError) as e:
        httpx.post(url, headers=hdrs(owner), json=cart(p["id"]), timeout=10)
    assert not isinstance(e.value, httpx.TimeoutException)  # a dropped connection, not a timeout

    assert len(proxy.swallowed) == 1 and proxy.swallowed[0].startswith(b"HTTP/1.1 201")  # the server DID answer 201
    rows = order_rows()
    assert len(rows) == 1  # ...and the order is committed
    committed_id = rows[0].id

    r = httpx.post(url, headers=hdrs(owner), json=cart(p["id"]), timeout=10)  # retry through the healthy proxy
    assert r.status_code == 200 and r.headers["Idempotent-Replay"] == "true" and r.json()["id"] == committed_id
    assert len(order_rows()) == 1 and audit_creates() == 1 and wrapper.responses == [201, 200]


def test_lost_response_then_edited_cart_is_a_conflict_not_a_second_order(client, owner, p, server, proxy):
    wrapper, _ = server
    wrapper.delay = 0.0
    url = f"http://127.0.0.1:{proxy.port}{ORDERS_PATH}"
    proxy.drop_next = 1
    with pytest.raises(httpx.TransportError):
        httpx.post(url, headers=hdrs(owner), json=cart(p["id"], "3"), timeout=10)
    r = httpx.post(url, headers=hdrs(owner), json=cart(p["id"], "4"), timeout=10)
    assert r.status_code == 409 and r.json()["code"] == "idempotency_conflict"
    assert len(order_rows()) == 1


def test_timeout_while_first_request_is_still_in_flight(client, owner, p, server, monkeypatch):
    """The client times out BEFORE the server commits (slow work inside the transaction). The retry
    arrives while the first request is still running, waits for it, and returns the same order."""
    wrapper, port = server
    wrapper.delay = 0.0
    url = f"http://127.0.0.1:{port}{ORDERS_PATH}"
    real = svc._build_items
    slow = {"n": 0}

    def slow_build(db, shop_id, raw):
        slow["n"] += 1
        if slow["n"] == 1:
            time.sleep(1.5)  # inside the winner's transaction, after its claim
        return real(db, shop_id, raw)

    monkeypatch.setattr(svc, "_build_items", slow_build)
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(url, headers=hdrs(owner), json=cart(p["id"]), timeout=0.5)
    assert order_rows() == []  # nothing committed yet: the first request is still in flight
    r = httpx.post(url, headers=hdrs(owner), json=cart(p["id"]), timeout=15)
    assert r.status_code == 200 and r.headers["Idempotent-Replay"] == "true"
    rows = order_rows()
    assert len(rows) == 1 and rows[0].id == r.json()["id"] and audit_creates() == 1
    assert slow["n"] == 1  # the retry never built a second cart
