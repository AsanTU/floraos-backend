from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.deps import current_user
from app.models import Role, Shop, User
from app.schemas import LoginIn, MeOut, RegisterIn, TokenOut
from app.security import create_token, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])

# Hash of a throwaway password: login on an unknown email still burns a bcrypt round,
# so response time doesn't reveal which emails exist.
_DUMMY_HASH = hash_password("not-a-real-password")


@router.post("/register", response_model=TokenOut, status_code=201)
def register(body: RegisterIn, db: Session = Depends(get_db)):
    email = body.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
    shop = Shop(name=body.shop_name, currency=body.currency, timezone=body.timezone)
    user = User(
        shop=shop, email=email, password_hash=hash_password(body.password), full_name=body.full_name, role=Role.owner
    )
    db.add_all([shop, user])
    db.flush()
    audit.record(db, user, "shop", shop.id, "create", {"name": shop.name})
    return TokenOut(access_token=create_token(user.id), user=MeOut.model_validate(user))


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    ok = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if not user or not ok or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    return TokenOut(access_token=create_token(user.id), user=MeOut.model_validate(user))


@router.get("/me", response_model=MeOut)
def me(user: User = Depends(current_user)):
    return user
