import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.deps import MANAGEMENT, require_roles
from app.models import Expense, Shop, User
from app.pagination import PageParams, paginate
from app.schemas import ExpenseIn, ExpenseOut, ExpenseUpdate, Page
from app.services import finance
from app.services.errors import NotFound

router = APIRouter(tags=["finance"])
manager = require_roles(*MANAGEMENT)


def _expense(db: Session, user: User, expense_id: int) -> Expense:
    e = db.scalar(select(Expense).where(Expense.id == expense_id, Expense.shop_id == user.shop_id))
    if e is None:
        raise NotFound("Expense")
    return e


def _filtered(user, category, date_from, date_to):
    stmt = select(Expense).where(Expense.shop_id == user.shop_id).order_by(Expense.spent_on.desc(), Expense.id.desc())
    if category:
        stmt = stmt.where(Expense.category == category)
    if date_from:
        stmt = stmt.where(Expense.spent_on >= date_from)
    if date_to:
        stmt = stmt.where(Expense.spent_on <= date_to)
    return stmt


@router.get("/expenses", response_model=Page[ExpenseOut])
def list_expenses(
    category: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    params: PageParams = Depends(),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    rows, total = paginate(db, _filtered(user, category, date_from, date_to), params)
    return Page(items=[ExpenseOut.model_validate(e) for e in rows], total=total, page=params.page, page_size=params.page_size)


@router.get("/expenses/export.csv")
def export_expenses(
    category: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "category", "description", "amount"])
    for e in db.scalars(_filtered(user, category, date_from, date_to)):
        w.writerow([e.spent_on.isoformat(), e.category, e.description or "", e.amount])
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=expenses.csv"})


@router.post("/expenses", response_model=ExpenseOut, status_code=201)
def create_expense(body: ExpenseIn, user: User = Depends(manager), db: Session = Depends(get_db)):
    e = Expense(shop_id=user.shop_id, created_by=user.id, **body.model_dump())
    db.add(e)
    db.flush()
    audit.record(db, user, "expense", e.id, "create", {"category": e.category, "amount": str(e.amount)})
    return e


@router.patch("/expenses/{expense_id}", response_model=ExpenseOut)
def update_expense(expense_id: int, body: ExpenseUpdate, user: User = Depends(manager), db: Session = Depends(get_db)):
    e = _expense(db, user, expense_id)
    data = body.model_dump(exclude_unset=True)
    changes = {k: [str(getattr(e, k)), str(v)] for k, v in data.items()}
    for k, v in data.items():
        setattr(e, k, v)
    audit.record(db, user, "expense", e.id, "update", changes)
    return e


@router.delete("/expenses/{expense_id}", status_code=204)
def delete_expense(expense_id: int, user: User = Depends(manager), db: Session = Depends(get_db)):
    e = _expense(db, user, expense_id)
    audit.record(db, user, "expense", e.id, "delete", {"category": e.category, "amount": str(e.amount), "spent_on": e.spent_on.isoformat()})
    db.delete(e)


@router.get("/finance/summary")
def finance_summary(
    date_from: date | None = None,
    date_to: date | None = None,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    shop = db.get(Shop, user.shop_id)
    today = finance.today(shop.timezone)
    start, end = date_from or today.replace(day=1), date_to or today
    if start > end:
        from fastapi import HTTPException

        raise HTTPException(422, "date_from must not be after date_to")
    return to_jsonable_python(finance.summary(db, shop, start, end))  # Decimals -> exact strings
