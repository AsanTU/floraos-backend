"""Pure unit tests: key validation and the request fingerprint (no database, no HTTP)."""
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.schemas import ItemIn, OrderCreate
from app.services import idempotency as idem
from app.services.errors import DomainError, IdempotencyConflict, InvalidIdempotencyKey


def fp(**over):
    body = {"customer_name": "Айгуль", "items": [{"product_id": 1, "qty": "2", "unit_price": "90"}]}
    body.update(over)
    return idem.fingerprint(OrderCreate(**body))


# ---------- key validation ----------
@pytest.mark.parametrize("key", ["tg:123:1", "tg:-1001234567890:4567", "tg:-5:99", "tg:1:999999999999", "tg:" + "9" * 20 + ":1"])
def test_valid_keys(key):
    assert idem.parse_key(key) == key


@pytest.mark.parametrize(
    "key",
    ["", "x", "tg:100:", "tg:-:5", "tg:-100:007", "tg:-0:5", "tg:0:5", "tg:1:0", "tg:1:2\n", "tg:١٢:3", "TG:1:2", " tg:1:2", "tg:1:2 ",
     "tg:+1:2", "tg:--1:2", "tg:1:-2", "tg:1:2:3", "tg:" + "9" * 21 + ":1", "tg:1:" + "9" * 13, "tg:1:2" + "x" * 200, "web:abc"],
)
def test_invalid_keys(key):
    with pytest.raises(InvalidIdempotencyKey) as e:
        idem.parse_key(key)
    assert e.value.status_code == 422 and e.value.code == "invalid_idempotency_key"


def test_parse_absent_header_is_none_empty_is_invalid():
    body = OrderCreate(items=[ItemIn(name="x", qty="1")])
    assert idem.parse(None, body) is None
    with pytest.raises(InvalidIdempotencyKey):
        idem.parse("", body)
    got = idem.parse("tg:1:2", body)
    assert got.key == "tg:1:2" and got.fingerprint.startswith("v1:") and len(got.fingerprint) == 67


# ---------- error shape ----------
def test_domain_error_body_is_additive():
    assert DomainError("x").body() == {"detail": "x"}
    assert DomainError("x", 422).body() == {"detail": "x"}
    c = IdempotencyConflict(5, 7)
    assert c.status_code == 409 and c.body()["code"] == "idempotency_conflict" and c.body()["meta"] == {"order_id": 5, "number": 7}


# ---------- fingerprint canonicalisation ----------
def test_same_request_same_fingerprint_key_order_irrelevant():
    a = idem.fingerprint_payload({"a": 1, "b": {"y": 1, "x": 2}})
    b = idem.fingerprint_payload({"b": {"x": 2, "y": 1}, "a": 1})
    assert a == b


def test_decimal_normalisation():
    assert fp(delivery_fee="10") == fp(delivery_fee="10.000") == fp(delivery_fee="10.00") == fp(delivery_fee=10)
    assert idem._dec(Decimal("1E+3")) == idem._dec(Decimal("1000.00")) == "1000"
    assert idem._dec(Decimal("2.50")) == "2.5" == idem._dec(Decimal("2.5"))
    assert idem._dec(Decimal("0.00")) == "0" == idem._dec(Decimal("-0"))
    assert fp(delivery_fee="10") != fp(delivery_fee="10.01")


def test_defaults_equal_explicit():
    assert fp() == fp(delivery_fee="0.00", discount="0", notes=None, customer_id=None, delivery_at=None)


def test_whitespace_trim_and_empty_is_null():
    assert fp(customer_name="Айгуль ") == fp(customer_name="  Айгуль") == fp()
    assert fp(notes="  ") == fp(notes=None) == fp(notes="")
    assert fp(customer_name="айгуль") != fp()  # case untouched
    assert fp(customer_name="Ай  гуль") != fp(customer_name="Ай гуль")  # internal whitespace untouched


def test_item_order_insensitive_duplicates_kept():
    a = {"product_id": 1, "qty": "2"}
    b = {"product_id": 2, "qty": "1", "name": "Лента"}
    assert fp(items=[a, b]) == fp(items=[b, a])
    assert fp(items=[{"product_id": 1, "qty": "2"}, {"product_id": 1, "qty": "2"}]) != fp(items=[{"product_id": 1, "qty": "4"}])
    assert fp(items=[a, a, b]) != fp(items=[a, b])


def test_item_qty_and_name_canonicalisation():
    assert fp(items=[{"name": "Розы ", "qty": "5"}]) == fp(items=[{"name": "Розы", "qty": "5.000"}])


def test_price_difference_changes_and_omitted_differs_from_explicit():
    base = {"product_id": 1, "qty": "2"}
    assert fp(items=[{**base, "unit_price": "90"}]) != fp(items=[{**base, "unit_price": "91"}])
    # the fingerprint describes the request, not its resolution against today's catalogue
    assert fp(items=[base]) != fp(items=[{**base, "unit_price": "90"}])


def test_timezone_same_instant_matches_naive_differs():
    utc = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
    bishkek = utc.astimezone(timezone(timedelta(hours=6)))
    assert fp(delivery_at=utc) == fp(delivery_at=bishkek)
    assert fp(delivery_at=utc) != fp(delivery_at=utc + timedelta(minutes=1))
    assert fp(delivery_at=utc.replace(tzinfo=None)) != fp(delivery_at=utc)


def test_unknown_type_is_rejected_not_silently_hashed():
    with pytest.raises(TypeError):
        idem.fingerprint_payload({"x": object()})
    with pytest.raises(TypeError):
        idem.fingerprint_payload({"x": 1.5})


def test_non_items_list_keeps_order():
    assert idem.fingerprint_payload({"payments": [1, 2]}) != idem.fingerprint_payload({"payments": [2, 1]})
    assert idem.fingerprint_payload({"items": [2, 1]}) == idem.fingerprint_payload({"items": [1, 2]})


# ---------- every field is covered ----------
FULL = {
    "customer_id": 7,
    "customer_name": "Айгуль",
    "customer_phone": "+996555000111",
    "florist_id": 3,
    "courier_id": 4,
    "delivery_address": "Бишкек, Чуй 1",
    "delivery_at": datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc),
    "delivery_fee": Decimal("100"),
    "discount": Decimal("5"),
    "notes": "позвонить",
    "items": [{"product_id": 1, "name": "Роза", "qty": Decimal("2"), "unit_price": Decimal("90"), "unit_cost": Decimal("30")}],
}
ITEM_FIELDS = FULL["items"][0]


def _mutate(value):
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, Decimal):
        return value + Decimal("1")
    if isinstance(value, str):
        return value + "!"
    if isinstance(value, datetime):
        return value + timedelta(hours=1)
    raise AssertionError(f"no mutator for {type(value)}: extend this test for the new field type")


def test_fingerprint_covers_every_order_field():
    # fails loudly when OrderCreate / ItemIn gain a field that FULL does not exercise
    assert set(FULL) == set(OrderCreate.model_fields), "OrderCreate changed: add the field to FULL"
    assert set(ITEM_FIELDS) == set(ItemIn.model_fields), "ItemIn changed: add the field to ITEM_FIELDS"
    base = idem.fingerprint(OrderCreate(**FULL))
    for name in OrderCreate.model_fields:
        payload = copy.deepcopy(FULL)
        if name == "items":
            continue
        payload[name] = _mutate(payload[name])
        assert idem.fingerprint(OrderCreate(**payload)) != base, f"field {name!r} is not part of the fingerprint"
    for name in ItemIn.model_fields:
        payload = copy.deepcopy(FULL)
        payload["items"][0][name] = _mutate(payload["items"][0][name])
        assert idem.fingerprint(OrderCreate(**payload)) != base, f"item field {name!r} is not part of the fingerprint"
    # a field set to None where it was set before also changes the fingerprint
    for name in OrderCreate.model_fields:
        if name in ("items", "delivery_fee", "discount"):
            continue
        payload = copy.deepcopy(FULL)
        payload[name] = None
        assert idem.fingerprint(OrderCreate(**payload)) != base, name
