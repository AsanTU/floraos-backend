from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models import MovementType, OrderStatus, PaymentMethod, Role

MoneyIn = Annotated[Decimal, Field(max_digits=12, decimal_places=2, ge=0)]
PositiveMoney = Annotated[Decimal, Field(max_digits=12, decimal_places=2, gt=0)]
QtyIn = Annotated[Decimal, Field(max_digits=12, decimal_places=3, gt=0)]

T = TypeVar("T")


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


# ---------- auth / staff ----------
class RegisterIn(BaseModel):
    shop_name: str = Field(min_length=2, max_length=200)
    full_name: str = Field(min_length=2, max_length=200)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    currency: str = Field(default="KGS", max_length=8)
    timezone: str = Field(default="Asia/Bishkek", max_length=50)

    @field_validator("timezone")
    @classmethod
    def valid_tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError("Unknown timezone")
        return v


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class ShopOut(ORM):
    id: int
    name: str
    currency: str
    timezone: str


class UserOut(ORM):
    id: int
    email: str
    full_name: str
    role: Role
    commission_pct: Decimal
    is_active: bool


class StaffDirectoryEntry(ORM):
    """Deliberately minimal: what an order assignee pick-list needs, nothing else."""
    id: int
    full_name: str
    role: Role


class MeOut(UserOut):
    shop: ShopOut


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: MeOut


class StaffCreate(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=200)
    password: str = Field(min_length=8, max_length=128)
    role: Role
    commission_pct: Decimal = Field(default=Decimal("0"), ge=0, le=100)


class StaffUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=200)
    role: Role | None = None
    commission_pct: Decimal | None = Field(default=None, ge=0, le=100)
    is_active: bool | None = None


# ---------- customers ----------
class CustomerIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=32)
    notes: str | None = None


class CustomerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=32)
    notes: str | None = None


class CustomerOut(ORM):
    id: int
    name: str
    phone: str | None
    notes: str | None
    created_at: datetime


class CustomerStats(CustomerOut):
    orders_count: int = 0
    total_spent: Decimal = Decimal("0")
    last_order_at: datetime | None = None


# ---------- inventory ----------
class ProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    unit: str = Field(default="шт", max_length=20)
    min_qty: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=3)
    cost_price: MoneyIn = Decimal("0")
    sale_price: MoneyIn = Decimal("0")
    initial_qty: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=3)


class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    unit: str | None = Field(default=None, max_length=20)
    min_qty: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=3)
    sale_price: MoneyIn | None = None
    is_active: bool | None = None


class ProductOut(ORM):
    id: int
    name: str
    unit: str
    stock_qty: Decimal
    min_qty: Decimal
    cost_price: Decimal | None  # None for non-management roles (see routers/inventory.py)
    sale_price: Decimal
    is_active: bool
    low_stock: bool = False


class ArrivalIn(BaseModel):
    qty: QtyIn
    unit_cost: MoneyIn
    note: str | None = Field(default=None, max_length=500)


class WriteoffIn(BaseModel):
    qty: QtyIn
    reason: str = Field(min_length=2, max_length=500)


class MovementOut(ORM):
    id: int
    product_id: int
    product_name: str
    type: MovementType
    qty_delta: Decimal
    qty_after: Decimal
    unit_cost: Decimal | None  # None for non-management roles
    order_id: int | None
    note: str | None
    user_id: int | None
    created_at: datetime


# ---------- orders ----------
class ItemIn(BaseModel):
    product_id: int | None = None
    name: str | None = Field(default=None, max_length=200)
    qty: QtyIn
    unit_price: MoneyIn | None = None
    unit_cost: MoneyIn | None = None


class OrderCreate(BaseModel):
    customer_id: int | None = None
    customer_name: str | None = Field(default=None, max_length=200)
    customer_phone: str | None = Field(default=None, max_length=32)
    florist_id: int | None = None
    courier_id: int | None = None
    delivery_address: str | None = Field(default=None, max_length=500)
    delivery_at: datetime | None = None
    delivery_fee: MoneyIn = Decimal("0")
    discount: MoneyIn = Decimal("0")
    notes: str | None = None
    items: list[ItemIn] = Field(min_length=1)


class OrderUpdate(BaseModel):
    customer_id: int | None = None
    florist_id: int | None = None
    courier_id: int | None = None
    delivery_address: str | None = Field(default=None, max_length=500)
    delivery_at: datetime | None = None
    delivery_fee: MoneyIn | None = None
    discount: MoneyIn | None = None
    notes: str | None = None
    items: list[ItemIn] | None = Field(default=None, min_length=1)


class StatusIn(BaseModel):
    status: OrderStatus
    reason: str | None = Field(default=None, max_length=300)


class PaymentIn(BaseModel):
    amount: Annotated[Decimal, Field(max_digits=12, decimal_places=2)]
    method: PaymentMethod
    note: str | None = Field(default=None, max_length=300)

    @field_validator("amount")
    @classmethod
    def nonzero(cls, v: Decimal) -> Decimal:
        if v == 0:
            raise ValueError("Amount must not be zero")
        return v


class ItemOut(ORM):
    id: int
    product_id: int | None
    name: str
    qty: Decimal
    unit_price: Decimal
    unit_cost: Decimal | None  # None for non-management roles
    line_total: Decimal


class PaymentOut(ORM):
    id: int
    amount: Decimal
    method: PaymentMethod
    note: str | None
    paid_at: datetime


class StaffRef(ORM):
    id: int
    full_name: str


class OrderOut(ORM):
    id: int
    number: int
    status: OrderStatus
    customer: CustomerOut | None
    florist: StaffRef | None
    courier: StaffRef | None
    delivery_address: str | None
    delivery_at: datetime | None
    delivery_fee: Decimal
    discount: Decimal
    total: Decimal
    paid: Decimal
    balance: Decimal
    notes: str | None
    items: list[ItemOut]
    payments: list[PaymentOut]
    created_at: datetime
    completed_at: datetime | None
    external_ref: str | None = None


class OrderRow(ORM):
    id: int
    number: int
    status: OrderStatus
    customer: CustomerOut | None
    florist: StaffRef | None
    courier: StaffRef | None
    delivery_at: datetime | None
    total: Decimal
    paid: Decimal
    balance: Decimal
    created_at: datetime


# ---------- finance ----------
class ExpenseIn(BaseModel):
    category: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    amount: PositiveMoney
    spent_on: date


class ExpenseUpdate(BaseModel):
    category: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    amount: PositiveMoney | None = None
    spent_on: date | None = None


class ExpenseOut(ORM):
    id: int
    category: str
    description: str | None
    amount: Decimal
    spent_on: date


class AuditOut(ORM):
    id: int
    user_id: int | None
    user_name: str | None = None
    entity: str
    entity_id: int | None
    action: str
    changes: dict | None
    created_at: datetime
