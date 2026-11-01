"""Migration 0004 up/down/up on a THROWAWAY database (never the shared test database, which the
session fixture keeps at head)."""
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.db import engine as shared_engine


@pytest.fixture
def scratch_url(monkeypatch):
    base = shared_engine.url
    name = f"floraos_mig_{uuid.uuid4().hex[:10]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", url)  # alembic/env.py reads it at run time
    try:
        yield url
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def state(url):
    eng = create_engine(url)
    try:
        insp = inspect(eng)
        cols = {c["name"] for c in insp.get_columns("orders")}
        idx = {i["name"]: i for i in insp.get_indexes("orders")}
        checks = {c["name"] for c in insp.get_check_constraints("orders")}
        return cols, idx, checks
    finally:
        eng.dispose()


def test_migration_0004_up_down_up(scratch_url):
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0003")
    cols, idx, checks = state(scratch_url)
    assert not {"external_ref", "request_fingerprint"} & cols
    assert "uq_order_shop_external_ref" not in idx and "ck_order_ref_fingerprint" not in checks

    eng = create_engine(scratch_url)
    with eng.begin() as c:  # a pre-existing order, created before the migration
        c.execute(text("INSERT INTO shops (name) VALUES ('S')"))
        c.execute(text("INSERT INTO orders (shop_id, number, status) VALUES (1, 1, 'new')"))

    command.upgrade(cfg, "0004")
    cols, idx, checks = state(scratch_url)
    assert {"external_ref", "request_fingerprint"} <= cols
    ix = idx["uq_order_shop_external_ref"]
    assert ix["unique"] and ix["column_names"] == ["shop_id", "external_ref"]
    assert "external_ref IS NOT NULL" in ix["dialect_options"]["postgresql_where"]
    assert "ck_order_ref_fingerprint" in checks
    with eng.begin() as c:  # no backfill: the old row has NULL/NULL
        assert tuple(c.execute(text("SELECT external_ref, request_fingerprint FROM orders")).one()) == (None, None)

    command.downgrade(cfg, "0003")
    cols, idx, checks = state(scratch_url)
    assert not {"external_ref", "request_fingerprint"} & cols
    assert "uq_order_shop_external_ref" not in idx and "ck_order_ref_fingerprint" not in checks
    with eng.begin() as c:
        assert c.execute(text("SELECT count(*) FROM orders")).scalar() == 1  # data intact

    command.upgrade(cfg, "head")
    cols, idx, checks = state(scratch_url)
    assert {"external_ref", "request_fingerprint"} <= cols and "uq_order_shop_external_ref" in idx
    eng.dispose()
