"""Idempotent order creation: key validation, request fingerprint, atomic claim.

Design: docs/idempotency-design.md (FloraOS repo). Summary:
  * the key travels in the `Idempotency-Key` header and is stored in `orders.external_ref`;
  * the fingerprint is `v1:` + SHA-256 of the canonical JSON of the validated OrderCreate;
  * `claim()` is ONE `INSERT ... ON CONFLICT (shop_id, external_ref) WHERE external_ref IS NOT NULL
    DO NOTHING RETURNING id`. A conflict is an empty result, never an exception, so the
    transaction stays usable and the loser can read the winner's row in the same request.

The whole scheme relies on READ COMMITTED (the PostgreSQL default, see app/db.py): under
REPEATABLE READ / SERIALIZABLE the losing INSERT raises a serialization failure.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import Order, OrderStatus
from app.schemas import OrderCreate
from app.services.errors import IdempotencyConflict, InvalidIdempotencyKey

HEADER = "Idempotency-Key"
MAX_KEY_LENGTH = 128  # == orders.external_ref column size

# Only the `tg:` namespace for now. A second namespace (e.g. `web:<uuid>`) is one more alternation.
# [0-9] not \d (non-ASCII digits), fullmatch not `$` (trailing newline), no leading zeros / `+` /
# whitespace: a non-canonical spelling is a 422, never normalised silently. Chat ids may be negative.
KEY_RE = re.compile(r"tg:(-?[1-9][0-9]{0,19}):([1-9][0-9]{0,11})")

FINGERPRINT_VERSION = "v1"
# Lists that are multisets (line order is an implementation artefact): sorted before hashing.
# Every other list keeps its order.
UNORDERED_LISTS = frozenset({"items"})


@dataclass(frozen=True)
class Idem:
    key: str
    fingerprint: str


def parse_key(raw: str) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_KEY_LENGTH or KEY_RE.fullmatch(raw) is None:
        raise InvalidIdempotencyKey()
    return raw


def _dec(d: Decimal) -> str:
    if d == 0:
        return "0"
    return format(d.normalize(), "f")


def _dt(v: datetime) -> str:
    if v.tzinfo is None or v.utcoffset() is None:
        return "naive:" + v.isoformat()
    return v.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _canon(value, field: str | None = None):
    """Canonical JSON-able form. Unknown types raise, so a new field type cannot be hashed by accident."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Enum):
        return _canon(value.value, field)
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        return _dec(value)
    if isinstance(value, str):
        s = value.strip()
        return s or None
    if isinstance(value, datetime):
        return _dt(value)
    if isinstance(value, dict):
        return {k: _canon(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        out = [_canon(v) for v in value]
        if field in UNORDERED_LISTS:
            out.sort(key=_dumps)
        return out
    raise TypeError(f"Cannot fingerprint value of type {type(value).__name__} (field {field!r})")


def _dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_json(payload: dict) -> str:
    """Canonical form of a dumped OrderCreate. All fields are iterated, none is listed by hand."""
    return _dumps(_canon(payload))


def fingerprint_payload(payload: dict) -> str:
    return f"{FINGERPRINT_VERSION}:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def fingerprint(body: OrderCreate) -> str:
    return fingerprint_payload(body.model_dump())


def parse(raw_key: str | None, body: OrderCreate) -> Idem | None:
    """None when the header is absent (legacy path, no dedupe); 422 when present but invalid.
    An empty header value counts as invalid, not as absent."""
    if raw_key is None:
        return None
    return Idem(parse_key(raw_key), fingerprint(body))


def find(db: Session, shop_id: int, key: str) -> Order | None:
    """Fast path / loser path: the committed order for (shop, key), or None.
    populate_existing so a row already in the identity map is refreshed from this statement's snapshot."""
    return db.scalar(
        select(Order)
        .where(Order.shop_id == shop_id, Order.external_ref == key)
        .execution_options(populate_existing=True)
    )


def claim(db: Session, *, shop_id: int, number: int, created_by: int, idem: Idem) -> int | None:
    """The atomic claim: key + fingerprint + order row in ONE statement.

    Returns the new order id (we WON), or None (a committed row for this key exists: we LOST).
    A concurrent in-flight claim makes PostgreSQL wait for that transaction first; if it commits
    we get None, if it rolls back we insert. No exception is raised for a conflict.
    """
    stmt = (
        pg_insert(Order)
        .values(
            shop_id=shop_id,
            number=number,
            status=OrderStatus.new,
            created_by=created_by,
            external_ref=idem.key,
            request_fingerprint=idem.fingerprint,
        )
        .on_conflict_do_nothing(index_elements=["shop_id", "external_ref"], index_where=text("external_ref IS NOT NULL"))
        .returning(Order.id)
    )
    return db.execute(stmt).scalar_one_or_none()


def replay_or_conflict(existing: Order, idem: Idem) -> Order:
    """Same fingerprint: the stored order (any status). Different: 409. Nothing is written."""
    if existing.request_fingerprint == idem.fingerprint:
        return existing
    raise IdempotencyConflict(existing.id, existing.number)
