from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditLog, User


def record(db: Session, user: User, entity: str, entity_id: int | None, action: str, changes: dict[str, Any] | None = None):
    db.add(
        AuditLog(
            shop_id=user.shop_id,
            user_id=user.id,
            entity=entity,
            entity_id=entity_id,
            action=action,
            changes=changes,
        )
    )
