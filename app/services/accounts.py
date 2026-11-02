"""Shop + owner creation shared by POST /auth/register and scripts/create_shop.py."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.models import Role, Shop, User
from app.schemas import RegisterIn
from app.security import hash_password


class EmailTaken(Exception):
    pass


def create_shop_with_owner(db: Session, body: RegisterIn) -> tuple[Shop, User]:
    """Flushes (no commit). `body` is already validated by RegisterIn, the single source of the
    email/password/timezone rules."""
    email = body.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise EmailTaken(email)
    shop = Shop(name=body.shop_name, currency=body.currency, timezone=body.timezone)
    user = User(
        shop=shop, email=email, password_hash=hash_password(body.password), full_name=body.full_name, role=Role.owner
    )
    db.add_all([shop, user])
    db.flush()
    audit.record(db, user, "shop", shop.id, "create", {"name": shop.name})
    return shop, user
