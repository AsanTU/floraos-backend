import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from app.config import get_settings

ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except ValueError:
        return False


def create_token(user_id: int) -> str:
    s = get_settings()
    exp = datetime.now(timezone.utc) + timedelta(minutes=s.access_token_expire_minutes)
    return jwt.encode({"sub": str(user_id), "exp": exp}, s.secret_key, algorithm=ALGORITHM)


def decode_token(token: str) -> int | None:
    try:
        payload = jwt.decode(token, get_settings().secret_key, algorithms=[ALGORITHM])
        return int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


API_KEY_PREFIX = "fos_"


def new_api_key() -> tuple[str, str]:
    """Return (plaintext, sha256 hex). 32 random bytes -> 43 url-safe chars. Plaintext is never stored."""
    token = API_KEY_PREFIX + secrets.token_urlsafe(32)
    return token, hash_api_key(token)


def hash_api_key(token: str) -> str:
    # High-entropy token, so a fast unsalted hash is appropriate and allows lookup by hash.
    return hashlib.sha256(token.encode()).hexdigest()


def is_api_key(token: str) -> bool:
    return token.startswith(API_KEY_PREFIX)


def api_key_matches(token: str, key_hash: str) -> bool:
    return hmac.compare_digest(hash_api_key(token), key_hash)
