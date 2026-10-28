"""Phase 0: per-shop service-key authentication."""
from datetime import datetime, timezone

from sqlalchemy import select, text

from app.db import SessionLocal, engine
from app.models import ApiKey, AuditLog, User
from scripts.create_bot_key import create_key, revoke_keys
from tests.conftest import register
from tests.test_flow import API, new_order, new_product


def mint(shop_id, name="bot"):
    with SessionLocal() as db:
        token, key = create_key(db, shop_id, name)
        db.commit()
        return token, key.id, key.key_prefix


def key_headers(token):
    return {"X-API-Key": token}


def two_shops(client, owner, other_owner):
    pa = new_product(client, owner, name="Rose A")
    pb = new_product(client, other_owner, name="Rose B")
    oa = new_order(client, owner, pa["id"], "1")
    ob = new_order(client, other_owner, pb["id"], "1")
    return pa, pb, oa, ob


def test_key_is_scoped_to_its_shop(client, owner, other_owner):
    pa, pb, oa, ob = two_shops(client, owner, other_owner)
    shop_a = 1  # sequences restart per test; `owner` registers first
    token, _, _ = mint(shop_a)
    h = key_headers(token)

    me = client.get(f"{API}/auth/me", headers=h)
    assert me.status_code == 200
    assert me.json()["shop"]["name"] == "Roses A"

    products = client.get(f"{API}/products", headers=h).json()["items"]
    assert [p["id"] for p in products] == [pa["id"]]
    orders = client.get(f"{API}/orders", headers=h).json()["items"]
    assert [o["id"] for o in orders] == [oa["id"]]

    assert client.get(f"{API}/orders/{oa['id']}", headers=h).status_code == 200
    assert client.get(f"{API}/orders/{ob['id']}", headers=h).status_code == 404


def test_bearer_fos_token_also_works(client, owner):
    token, _, _ = mint(1)
    assert client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_wrong_flipped_and_revoked_keys_get_401(client, owner):
    token, _, prefix = mint(1)
    flipped = token[:-1] + ("A" if token[-1] != "A" else "B")
    for bad in ("fos_nonsense", flipped, "not-a-key", ""):
        r = client.get(f"{API}/orders", headers={"X-API-Key": bad})
        assert r.status_code == 401, bad
        assert r.json()["detail"] == "Not authenticated"
    assert client.get(f"{API}/orders", headers=key_headers(token)).status_code == 200

    with SessionLocal() as db:
        assert revoke_keys(db, prefix) == 1
        db.commit()
    r = client.get(f"{API}/orders", headers=key_headers(token))
    assert r.status_code == 401
    assert r.json()["detail"] == "Not authenticated"


def test_key_of_deactivated_service_user_is_rejected(client, owner):
    token, key_id, _ = mint(1)
    with SessionLocal() as db:
        db.get(User, db.get(ApiKey, key_id).user_id).is_active = False
        db.commit()
    assert client.get(f"{API}/orders", headers=key_headers(token)).status_code == 401


def test_jwt_still_works_and_key_header_does_not_leak_into_jwt(client, owner):
    assert client.get(f"{API}/auth/me", headers=owner).status_code == 200
    assert client.get(f"{API}/auth/me").status_code == 401
    # a bogus X-API-Key is not rescued by a valid JWT
    assert client.get(f"{API}/auth/me", headers={**owner, "X-API-Key": "fos_bad"}).status_code == 401


def test_write_with_key_is_audited_as_service_user(client, owner):
    token, key_id, _ = mint(1)
    h = key_headers(token)
    p = new_product(client, owner)
    new_order(client, h, p["id"], "2")
    with SessionLocal() as db:
        svc_id = db.get(ApiKey, key_id).user_id
        row = db.scalars(select(AuditLog).where(AuditLog.entity == "order").order_by(AuditLog.id.desc())).first()
        assert row.user_id == svc_id
        assert db.get(User, svc_id).email == "bot-1@telegram.invalid"


def test_service_user_has_unusable_password(client, owner):
    from app.security import verify_password

    mint(1)
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.email == "bot-1@telegram.invalid"))
        assert not verify_password("!", u.password_hash) and not verify_password("password123", u.password_hash)


def test_last_used_at_is_updated(client, owner):
    token, key_id, _ = mint(1)
    client.get(f"{API}/orders", headers=key_headers(token))
    with SessionLocal() as db:
        assert db.get(ApiKey, key_id).last_used_at is not None


def test_db_stores_no_plaintext_key(client, owner):
    token, _, prefix = mint(1)
    with engine.connect() as c:
        row = c.execute(text("SELECT * FROM api_keys")).mappings().one()
    assert token not in [str(v) for v in row.values()]
    assert len(row["key_hash"]) == 64 and row["key_hash"] != token
    assert row["key_prefix"] == prefix and prefix != token
