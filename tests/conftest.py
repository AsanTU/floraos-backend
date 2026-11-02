import os

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg2://asan@localhost:5432/floraos_panel_test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production-0123456789")

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import engine
from app.main import app
from app.ratelimit import set_login_limiter


@pytest.fixture(scope="session", autouse=True)
def _schema():
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    yield


@pytest.fixture(autouse=True)
def _clean():
    set_login_limiter(None)  # failed-login counters are process-global: fresh for every test
    with engine.begin() as c:
        c.execute(text("TRUNCATE shops, users, customers, products, stock_movements, orders, order_items, payments, expenses, audit_log RESTART IDENTITY CASCADE"))
    yield


@pytest.fixture
def client():
    return TestClient(app)


def register(client, email="owner@a.kg", shop="Roses A"):
    r = client.post("/api/v1/auth/register", json={"shop_name": shop, "full_name": "Owner", "email": email, "password": "password123"})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def owner(client):
    return register(client)


@pytest.fixture
def other_owner(client):
    return register(client, "owner@b.kg", "Roses B")


def make_staff(client, owner, role, email, commission="0"):
    r = client.post("/api/v1/staff", headers=owner, json={"email": email, "full_name": role.title(), "password": "password123", "role": role, "commission_pct": commission})
    assert r.status_code == 201, r.text
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "password123"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}, r.json()["id"]
