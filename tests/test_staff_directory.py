"""GET /staff/directory: minimal assignee pick-list for the front desk (no email/commission/flags)."""
import pytest

from app.db import SessionLocal
from app.models import User
from tests.conftest import make_staff
from tests.test_bot_auth import key_headers
from tests.test_key_scope import mint
from tests.test_flow import API

URL = f"{API}/staff/directory"


@pytest.fixture
def shop(client, owner):
    manager_h, _ = make_staff(client, owner, "manager", "m@a.kg")
    florist_h, florist_id = make_staff(client, owner, "florist", "f@a.kg", commission="7.77")
    courier_h, courier_id = make_staff(client, owner, "courier", "c@a.kg")
    return dict(owner=owner, manager=manager_h, florist=florist_h, courier=courier_h, florist_id=florist_id, courier_id=courier_id)


@pytest.mark.parametrize("who", ["owner", "manager", "florist"])
def test_front_desk_and_management_get_the_directory(client, shop, who):
    r = client.get(URL, headers=shop[who])
    assert r.status_code == 200
    rows = r.json()
    # only florists and couriers: not the owner, not the manager, not bot service users
    assert {(u["id"], u["role"]) for u in rows} == {(shop["florist_id"], "florist"), (shop["courier_id"], "courier")}
    assert {u["full_name"] for u in rows} == {"Florist", "Courier"}


def test_courier_is_denied(client, shop):
    r = client.get(URL, headers=shop["courier"])
    assert r.status_code == 403
    assert r.json() == {"detail": "Insufficient permissions"}
    assert "@a.kg" not in r.text


def test_unauthenticated_is_401(client, shop):
    assert client.get(URL).status_code == 401


@pytest.mark.parametrize("who", ["owner", "florist"])
def test_only_id_full_name_and_role(client, shop, who):
    r = client.get(URL, headers=shop[who])
    rows = r.json()
    assert rows and all(set(u) == {"id", "full_name", "role"} for u in rows)
    for secret in ("@a.kg", "7.77", "commission", "email", "password", "hash", "is_active", "$2b$", "argon"):
        assert secret not in r.text, secret


def test_inactive_users_are_excluded(client, shop):
    extra_h, extra_id = make_staff(client, shop["owner"], "florist", "f2@a.kg")
    assert len(client.get(URL, headers=shop["florist"]).json()) == 3
    assert client.patch(f"{API}/staff/{extra_id}", headers=shop["owner"], json={"is_active": False}).status_code == 200
    ids = {u["id"] for u in client.get(URL, headers=shop["florist"]).json()}
    assert extra_id not in ids and ids == {shop["florist_id"], shop["courier_id"]}


def test_tenant_isolation(client, shop, other_owner):
    b_florist_h, b_florist_id = make_staff(client, other_owner, "florist", "bf@b.kg")
    make_staff(client, other_owner, "courier", "bc@b.kg")
    a = client.get(URL, headers=shop["florist"]).json()
    b = client.get(URL, headers=b_florist_h).json()
    assert b_florist_id not in {u["id"] for u in a} and shop["florist_id"] not in {u["id"] for u in b}
    assert len(a) == 2 and len(b) == 2
    # an owner of a shop without florists/couriers sees an empty list, not another shop's people
    assert client.get(URL, headers=other_owner).json() != a
    with SessionLocal() as db:
        db.query(User).filter(User.email.in_(["bf@b.kg", "bc@b.kg"])).update({"is_active": False})
        db.commit()
    assert client.get(URL, headers=other_owner).json() == []


def test_directory_does_not_shadow_staff_routes(client, shop):
    assert client.get(f"{API}/staff", headers=shop["owner"]).status_code == 200
    assert client.get(f"{API}/staff", headers=shop["florist"]).status_code == 403  # /staff stays management-only
    assert client.patch(f"{API}/staff/{shop['florist_id']}", headers=shop["owner"], json={"full_name": "Renamed"}).status_code == 200
    assert "Renamed" in {u["full_name"] for u in client.get(URL, headers=shop["manager"]).json()}


def test_reports_key_is_denied(client, shop):
    token, _, _ = mint(1, "reports")
    for headers in (key_headers(token), {"Authorization": f"Bearer {token}"}):
        r = client.get(URL, headers=headers)
        assert r.status_code == 403
        assert r.json() == {"detail": "Key scope does not allow this endpoint"}


def test_read_key_behaviour_is_unchanged_by_the_directory(client, shop):
    """A `read` key is a manager-role service user that may GET anything a manager can (README: it already reads
    the full /staff incl. emails). The directory is a strict subset of that, so it adds no exposure; it is not special-cased."""
    token, _, _ = mint(1, "read")
    assert client.get(f"{API}/staff", headers=key_headers(token)).status_code == 200
    r = client.get(URL, headers=key_headers(token))
    assert r.status_code == 200
    assert all(set(u) == {"id", "full_name", "role"} for u in r.json())
    assert {u["role"] for u in r.json()} == {"florist", "courier"}  # the bot service user (manager role) is not listed
    assert client.post(URL, headers=key_headers(token), json={}).status_code in (403, 405)
