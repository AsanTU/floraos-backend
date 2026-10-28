# FloraOS Backend

API for FloraOS — an operating system for flower shops. FastAPI + PostgreSQL + SQLAlchemy 2 + Alembic.
Frontend: [floraos-frontend](https://github.com/AsanTU/floraos-frontend).

## Run locally
```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
createdb floraos_panel && createdb floraos_panel_test
cp .env.example .env            # set SECRET_KEY (openssl rand -hex 32) and DATABASE_URL
.venv/bin/alembic upgrade head
.venv/bin/python -m scripts.seed          # optional demo shop: demo@floraos.kg / demo12345
.venv/bin/uvicorn app.main:app --port 8000
.venv/bin/python -m pytest                # uses floraos_panel_test
```
API docs: http://127.0.0.1:8000/docs

## The core chain
Order → stock → payment/expense → profit → dashboard, from one source of truth (`app/services/finance.py`).
- Stock is deducted when an order enters **in progress**, returned on **cancel**. Every change is a row in `stock_movements`; products are row-locked so concurrent orders cannot oversell.
- Revenue is recognised when an order is **completed**. Cash received, receivables and expenses are separate figures.
- Profit = revenue − COGS − florist commissions − write-offs − operating expenses. COGS uses a cost snapshot taken at deduction time (moving-average cost).
- Money is `NUMERIC(12,2)` / `Decimal`, serialised as strings.

## Multi-tenancy & access
Every table carries `shop_id`; every query filters by the caller's shop (cross-shop access returns 404). Roles: owner, manager (full), florist (orders, stock, customers), courier (own deliveries only). Writes are recorded in `audit_log`.

## Bot service keys
A per-shop service key lets the Telegram bot call the API as that shop (the shop comes from the key, never from the request). Mint one: `.venv/bin/python -m scripts.create_bot_key --shop-id 1 --name bot` (plaintext printed once; only its sha256 is stored). Send it as `X-API-Key: fos_...` (or `Authorization: Bearer fos_...`). Keys act as a per-shop service user (`bot-<shop>@telegram.invalid`, role manager, no password login). Revoke with `--revoke <prefix>`. JWT auth is unchanged.

## Not done yet
Delivery module, analytics beyond the dashboard, settings, Poster integration, AI assistant, password reset, login rate-limiting, backups, deployment config.
