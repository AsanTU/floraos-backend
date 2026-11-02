from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import current_user
from app.models import User
from app.ratelimit import client_ip, get_login_limiter
from app.schemas import LoginIn, MeOut, RegisterIn, TokenOut
from app.security import create_token, hash_password, verify_password
from app.services import accounts

router = APIRouter(prefix="/auth", tags=["auth"])

# Hash of a throwaway password: login on an unknown email still burns a bcrypt round,
# so response time doesn't reveal which emails exist.
_DUMMY_HASH = hash_password("not-a-real-password")


def require_registration_open() -> None:
    # A dependency (not a check in the body) so a closed switch answers 403 even for an invalid payload.
    if not get_settings().registration_enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Registration is disabled. Contact the administrator to get an account.")


@router.post("/register", response_model=TokenOut, status_code=201, dependencies=[Depends(require_registration_open)])
def register(body: RegisterIn, db: Session = Depends(get_db)):
    try:
        _, user = accounts.create_shop_with_owner(db, body)
    except accounts.EmailTaken:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
    return TokenOut(access_token=create_token(user.id), user=MeOut.model_validate(user))


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    email, ip, limiter = body.email.lower(), client_ip(request), get_login_limiter()
    wait = limiter.retry_after(email, ip)
    if wait:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(wait)},
        )
    user = db.scalar(select(User).where(User.email == email))
    ok = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if not user or not ok or not user.is_active:
        limiter.record_failure(email, ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    limiter.record_success(email)
    return TokenOut(access_token=create_token(user.id), user=MeOut.model_validate(user))


@router.get("/me", response_model=MeOut)
def me(user: User = Depends(current_user)):
    return user
