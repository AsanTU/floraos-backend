from datetime import datetime, timedelta, timezone

from fastapi import Depends, Header, Request, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import ApiKey, Role, User
from app.security import decode_token, hash_api_key, is_api_key

bearer = HTTPBearer(auto_error=False)

MANAGEMENT = (Role.owner, Role.manager)
FRONT_DESK = (Role.owner, Role.manager, Role.florist)

def sees_costs(user: User) -> bool:
    """Cost prices, unit costs and commission/staff data are for owner and manager only."""
    return user.role in MANAGEMENT


LAST_USED_THROTTLE = timedelta(minutes=1)


def _user_from_api_key(token: str, db: Session) -> User | None:
    key = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(token), ApiKey.revoked_at.is_(None)))
    if key is None:
        return None
    user = db.get(User, key.user_id)
    if user is None or not user.is_active or user.shop_id != key.shop_id:
        return None
    now = datetime.now(timezone.utc)
    # Throttled: at most one write per minute; rides the request's normal commit.
    if key.last_used_at is None or now - key.last_used_at > LAST_USED_THROTTLE:
        key.last_used_at = now
    return user


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _request_api_key_token(creds, x_api_key) -> str | None:
    return x_api_key or (creds.credentials if creds and is_api_key(creds.credentials) else None)


def enforce_key_scope(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> None:
    """App-wide dependency (registered on FastAPI(...) in main.py, so it covers every route,
    including public ones like /auth/register and any router added later): a valid `read`-scoped
    service key may only use safe methods. Unknown/revoked keys fall through to current_user's 401."""
    if request.method in SAFE_METHODS:
        return
    token = _request_api_key_token(creds, x_api_key)
    if token is None or not is_api_key(token):
        return
    scope = db.scalar(select(ApiKey.scope).where(ApiKey.key_hash == hash_api_key(token), ApiKey.revoked_at.is_(None)))
    if scope is not None and scope != "write":  # fail closed on anything but "write"
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Read-only key")


def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> User:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    # Service key: X-API-Key header, or a bearer token with the fos_ prefix (JWTs never start with it).
    token = _request_api_key_token(creds, x_api_key)
    if token is not None:
        user = _user_from_api_key(token, db) if is_api_key(token) else None
        if user is None:
            raise unauthorized
        return user
    if creds is None:
        raise unauthorized
    user_id = decode_token(creds.credentials)
    user = db.get(User, user_id) if user_id else None
    if user is None or not user.is_active:
        raise unauthorized
    return user


def require_roles(*roles: Role):
    def checker(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return user

    return checker
