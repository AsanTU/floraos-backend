"""Pilot hardening 3: scripts/create_shop.py (owner provisioning while registration is closed)."""
import subprocess
import sys

import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import AuditLog, Role, Shop, User
from scripts import create_shop as cli
from tests.test_flow import API, new_product

PW = "Sup3r-secret-pilot-pw"
BASE = ["--shop-name", "Pilot Roses", "--owner-name", "Aigul Owner", "--email", "Aigul@Pilot.KG"]


@pytest.fixture
def pw_env(monkeypatch):
    monkeypatch.setenv(cli.PASSWORD_ENV, PW)


def totals():
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(Shop)), db.scalar(select(func.count()).select_from(User))


def login(client, email="aigul@pilot.kg", password=PW):
    r = client.post(f"{API}/auth/login", json={"email": email, "password": password})
    return r, {"Authorization": f"Bearer {r.json().get('access_token')}"}


def test_creates_shop_and_owner_who_can_log_in(client, pw_env, capsys):
    assert cli.main(BASE) == 0
    out = capsys.readouterr()
    assert "Created shop id=1" in out.out and "owner id=1" in out.out and "email=aigul@pilot.kg" in out.out
    assert PW not in out.out + out.err
    r, h = login(client)
    assert r.status_code == 200
    me = client.get(f"{API}/auth/me", headers=h).json()
    assert me["role"] == "owner" and me["shop"]["name"] == "Pilot Roses" and me["full_name"] == "Aigul Owner"
    assert me["shop"]["currency"] == "KGS" and me["shop"]["timezone"] == "Asia/Bishkek"
    with SessionLocal() as db:
        u = db.scalar(select(User))
        assert u.role == Role.owner and u.password_hash != PW and PW not in u.password_hash


def test_owner_sees_only_own_shop(client, owner, pw_env, capsys):
    mine = new_product(client, owner, name="Shop A rose")  # shop 1, created through the normal path
    assert cli.main(BASE) == 0
    _, h = login(client)
    assert client.get(f"{API}/products", headers=h).json()["total"] == 0
    assert client.get(f"{API}/orders", headers=h).json()["total"] == 0
    assert client.get(f"{API}/customers", headers=h).json()["total"] == 0
    staff = client.get(f"{API}/staff", headers=h).json()
    assert [u["email"] for u in staff] == ["aigul@pilot.kg"]
    assert client.get(f"{API}/audit", headers=h).json()["total"] == 1  # only its own creation row
    mine_p = client.get(f"{API}/products", headers=owner).json()
    assert [p["name"] for p in mine_p["items"]] == ["Shop A rose"] and mine["id"]
    # and the first shop's owner does not see the new one
    assert [u["email"] for u in client.get(f"{API}/staff", headers=owner).json()] == ["owner@a.kg"]


def test_writes_the_same_audit_row_as_register(client, pw_env, capsys):
    assert cli.main(BASE) == 0
    client.post(f"{API}/auth/register", json={"shop_name": "Via API", "full_name": "Api Owner", "email": "api@x.kg", "password": PW})
    with SessionLocal() as db:
        rows = db.scalars(select(AuditLog).order_by(AuditLog.id)).all()
        assert len(rows) == 2
        a, b = rows
        assert (a.entity, a.action, a.changes) == ("shop", "create", {"name": "Pilot Roses"})
        assert (b.entity, b.action) == (a.entity, a.action)
        assert a.shop_id == 1 and a.user_id == 1 and a.entity_id == 1


def test_refuses_duplicate_email_case_insensitively(client, pw_env, capsys):
    assert cli.main(BASE) == 0
    capsys.readouterr()
    before = totals()
    assert cli.main(["--shop-name", "Other Shop", "--owner-name", "Someone", "--email", "AIGUL@pilot.kg"]) == 1
    out = capsys.readouterr()
    assert "already registered" in out.err and PW not in out.out + out.err
    assert totals() == before  # no half-created shop


def test_refuses_duplicate_shop_name_unless_allowed(client, pw_env, capsys):
    assert cli.main(BASE) == 0
    before = totals()
    dup = ["--shop-name", "pilot ROSES", "--owner-name", "Second Owner", "--email", "second@pilot.kg"]
    assert cli.main(dup) == 1
    assert "already exists" in capsys.readouterr().err and totals() == before
    assert cli.main(dup + ["--allow-same-shop-name"]) == 0
    assert totals() == (before[0] + 1, before[1] + 1)


BAD = [  # (field named in the message, register payload override)
    ("email", {"email": "not-an-email"}),
    ("password", {"password": "short"}),
    ("timezone", {"timezone": "Nowhere/City"}),
    ("shop_name", {"shop_name": "x"}),
]
FLAGS = {"shop_name": "--shop-name", "full_name": "--owner-name", "email": "--email", "timezone": "--timezone"}


@pytest.mark.parametrize("field,override", BAD, ids=[b[0] for b in BAD])
def test_same_validation_as_register(client, monkeypatch, capsys, field, override):
    good = {"shop_name": "Valid Shop", "full_name": "Valid Owner", "email": "valid@x.kg", "password": PW}
    # the register endpoint rejects it ...
    assert client.post(f"{API}/auth/register", json={**good, **override}).status_code == 422
    # ... and so does the script, creating nothing and never echoing the password
    data = {**good, **override}
    monkeypatch.setenv(cli.PASSWORD_ENV, data["password"])
    argv = [x for k, flag in FLAGS.items() if k in data for x in (flag, data[k])]
    assert cli.main(argv) == 2
    out = capsys.readouterr()
    assert "Invalid" in out.err and field in out.err
    assert data["password"] not in out.out + out.err
    assert totals() == (0, 0)


def test_password_via_hidden_prompt_when_env_unset(client, monkeypatch, capsys):
    monkeypatch.delenv(cli.PASSWORD_ENV, raising=False)
    answers = iter([PW, PW])
    prompts = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": (prompts.append(prompt), next(answers))[1])
    assert cli.main(BASE) == 0
    assert len(prompts) == 2
    assert PW not in "".join(capsys.readouterr())
    assert login(client)[0].status_code == 200


def test_prompt_mismatch_creates_nothing(client, monkeypatch, capsys):
    monkeypatch.delenv(cli.PASSWORD_ENV, raising=False)
    answers = iter([PW, PW + "x"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.main(BASE) == 2
    assert "do not match" in capsys.readouterr().err and totals() == (0, 0)


def test_password_is_never_a_command_line_argument(client, pw_env, capsys):
    for flag in ("--password", "--pw", "--owner-password"):
        with pytest.raises(SystemExit) as e:
            cli.main(BASE + [flag, PW])
        assert e.value.code == 2
    assert PW not in capsys.readouterr().err  # argparse's error message must not echo it either
    assert totals() == (0, 0)
    out = subprocess.run([sys.executable, "-m", "scripts.create_shop", "--help"], capture_output=True, text=True).stdout
    assert "FLORAOS_OWNER_PASSWORD" in out and "--password" not in out.replace("password ", "")
