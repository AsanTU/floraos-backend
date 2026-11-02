"""Migration 0005 (api_keys.scope may be 'reports') up/down/up on a THROWAWAY database."""
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.test_migration_0004 import scratch_url  # noqa: F401  (fixture)


def check_sql(url):
    eng = create_engine(url)
    try:
        return {c["name"]: c["sqltext"] for c in inspect(eng).get_check_constraints("api_keys")}["ck_api_keys_scope"]
    finally:
        eng.dispose()


def add_key(c, name, scope, h):
    c.execute(
        text("INSERT INTO api_keys (shop_id, user_id, name, key_hash, key_prefix, scope) VALUES (1, 1, :n, :h, 'fos_x', :s)"),
        {"n": name, "h": h, "s": scope},
    )


def test_migration_0005_up_down_up(scratch_url):  # noqa: F811
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0004")
    assert "'reports'" not in check_sql(scratch_url)

    eng = create_engine(scratch_url)
    with eng.begin() as c:
        c.execute(text("INSERT INTO shops (name) VALUES ('S')"))
        c.execute(text("INSERT INTO users (shop_id, email, password_hash, full_name, role) VALUES (1, 'bot@x.invalid', '!', 'Bot', 'manager')"))
        add_key(c, "old-read", "read", "h1")
        add_key(c, "old-write", "write", "h2")
    with pytest.raises(IntegrityError):  # not allowed before 0005
        with eng.begin() as c:
            add_key(c, "r", "reports", "h3")

    command.upgrade(cfg, "0005")
    assert "'reports'" in check_sql(scratch_url)
    with eng.begin() as c:
        rows = c.execute(text("SELECT name, scope, revoked_at IS NULL FROM api_keys ORDER BY id")).all()
        assert [tuple(r) for r in rows] == [("old-read", "read", True), ("old-write", "write", True)]  # unchanged
        add_key(c, "rep", "reports", "h3")
    with pytest.raises(IntegrityError):  # still a closed list
        with eng.begin() as c:
            add_key(c, "bad", "admin", "h4")

    command.downgrade(cfg, "0004")  # works with a reports key present: it is revoked, never widened to read-and-active
    assert "'reports'" not in check_sql(scratch_url)
    with eng.begin() as c:
        rows = c.execute(text("SELECT name, scope, revoked_at IS NULL FROM api_keys ORDER BY id")).all()
        assert [tuple(r) for r in rows] == [("old-read", "read", True), ("old-write", "write", True), ("rep", "read", False)]
    with pytest.raises(IntegrityError):
        with eng.begin() as c:
            add_key(c, "r2", "reports", "h5")

    command.upgrade(cfg, "head")
    assert "'reports'" in check_sql(scratch_url)
    with eng.begin() as c:
        add_key(c, "rep2", "reports", "h6")
        assert c.execute(text("SELECT count(*) FROM api_keys")).scalar() == 4
    eng.dispose()
