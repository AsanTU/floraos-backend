from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.deps import MANAGEMENT, current_user, require_roles
from app.models import Role, User
from app.schemas import StaffCreate, StaffUpdate, UserOut
from app.security import hash_password

router = APIRouter(prefix="/staff", tags=["staff"])


@router.get("", response_model=list[UserOut])
def list_staff(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(User).where(User.shop_id == user.shop_id).order_by(User.full_name)).all()


@router.post("", response_model=UserOut, status_code=201)
def create_staff(body: StaffCreate, user: User = Depends(require_roles(*MANAGEMENT)), db: Session = Depends(get_db)):
    if body.role == Role.owner and user.role != Role.owner:
        raise HTTPException(403, "Only an owner can create owners")
    email = body.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(409, "Email already registered")
    new = User(
        shop_id=user.shop_id,
        email=email,
        password_hash=hash_password(body.password),
        full_name=body.full_name,
        role=body.role,
        commission_pct=body.commission_pct,
    )
    db.add(new)
    db.flush()
    audit.record(db, user, "user", new.id, "create", {"email": email, "role": body.role.value})
    return new


@router.patch("/{user_id}", response_model=UserOut)
def update_staff(
    user_id: int, body: StaffUpdate, user: User = Depends(require_roles(Role.owner)), db: Session = Depends(get_db)
):
    target = db.scalar(select(User).where(User.id == user_id, User.shop_id == user.shop_id))
    if target is None:
        raise HTTPException(404, "User not found")
    data = body.model_dump(exclude_unset=True)
    demoting = target.role == Role.owner and (data.get("role", Role.owner) != Role.owner or data.get("is_active") is False)
    if demoting:
        owners = db.scalar(
            select(func.count()).select_from(User).where(User.shop_id == user.shop_id, User.role == Role.owner, User.is_active)
        )
        if owners <= 1:
            raise HTTPException(409, "A shop must keep at least one active owner")
    changes = {}
    for key, value in data.items():
        changes[key] = [str(getattr(target, key)), str(value)]
        setattr(target, key, value)
    audit.record(db, user, "user", target.id, "update", changes)
    return target
