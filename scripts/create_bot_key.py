"""Mint or revoke a per-shop bot service key.

  python -m scripts.create_bot_key --shop-id 1 --name bot [--scope read|write]
  python -m scripts.create_bot_key --set-scope fos_AbCd1234 read
  python -m scripts.create_bot_key --revoke fos_AbCd1234

Default scope is `read` (GET/HEAD/OPTIONS only; least privilege). Use --scope write explicitly.
The plaintext key is printed once and never stored (only its sha256).
"""
import argparse
import sys
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import ApiKey, Role, Shop, User
from app.security import API_KEY_PREFIX, new_api_key

SCOPES = ("read", "write")
PREFIX_LEN = len(API_KEY_PREFIX) + 8


def get_or_create_service_user(db: Session, shop_id: int) -> User:
    email = f"bot-{shop_id}@telegram.invalid"
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        # "!" is not a valid bcrypt hash, so password login can never succeed.
        user = User(shop_id=shop_id, email=email, password_hash="!", full_name="Bot", role=Role.manager)
        db.add(user)
        db.flush()
    return user


# NOTE: the function default stays "write" for backward compatibility with existing callers/tests;
# the CLI (main) defaults to "read" and always passes the scope explicitly.
# NOTE: the function default stays "write" for backward compatibility with existing callers/tests;
# the CLI (main) defaults to "read" and always passes the scope explicitly.
def create_key(db: Session, shop_id: int, name: str, scope: str = "write") -> tuple[str, ApiKey]:
    if scope not in SCOPES:
        raise ValueError(f"Invalid scope {scope!r}")
    if db.get(Shop, shop_id) is None:
        raise ValueError(f"Shop {shop_id} not found")
    user = get_or_create_service_user(db, shop_id)
    token, key_hash = new_api_key()
    key = ApiKey(shop_id=shop_id, user_id=user.id, name=name, key_hash=key_hash, key_prefix=token[:PREFIX_LEN], scope=scope)
    db.add(key)
    db.flush()
    return token, key


def revoke_keys(db: Session, prefix: str) -> int:
    keys = db.scalars(select(ApiKey).where(ApiKey.key_prefix == prefix, ApiKey.revoked_at.is_(None))).all()
    for k in keys:
        k.revoked_at = datetime.now(timezone.utc)
    return len(keys)


def set_scope(db: Session, prefix: str, scope: str) -> int:
    if scope not in SCOPES:
        raise ValueError(f"Invalid scope {scope!r}")
    keys = db.scalars(select(ApiKey).where(ApiKey.key_prefix == prefix, ApiKey.revoked_at.is_(None))).all()
    for k in keys:
        k.scope = scope
    return len(keys)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shop-id", type=int)
    ap.add_argument("--name", default="bot")
    ap.add_argument("--revoke", metavar="PREFIX", help="revoke the key(s) with this exact prefix (as printed on creation)")
    ap.add_argument("--scope", choices=SCOPES, default="read", help="scope of the new key (default: read)")
    ap.add_argument("--set-scope", nargs=2, metavar=("PREFIX", "SCOPE"), help="change the scope of an existing active key")
    args = ap.parse_args()
    if args.set_scope and args.set_scope[1] not in SCOPES:
        ap.error("--set-scope SCOPE must be read or write")
    if not args.revoke and not args.set_scope and args.shop_id is None:
        ap.error("--shop-id is required (or use --revoke / --set-scope)")
    with SessionLocal() as db:
        if args.set_scope:
            n = set_scope(db, *args.set_scope)
            db.commit()
            print(f"Set scope '{args.set_scope[1]}' on {n} key(s) with prefix {args.set_scope[0]}")
            return 0 if n else 1
        if args.revoke:
            n = revoke_keys(db, args.revoke)
            db.commit()
            print(f"Revoked {n} key(s)")
            return 0 if n else 1
        try:
            token, key = create_key(db, args.shop_id, args.name, args.scope)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        db.commit()
    print(f"Key for shop {key.shop_id} ({key.name}), prefix {key.key_prefix}, scope {key.scope}")
    print("Store it now, it will not be shown again:")
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
