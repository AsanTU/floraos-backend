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
A per-shop service key lets the Telegram bot call the API as that shop (the shop comes from the key, never from the request). Send it as `X-API-Key: fos_...` (or `Authorization: Bearer fos_...`). Keys act as a per-shop service user (`bot-<shop>@telegram.invalid`, role manager, no password login). Only the sha256 is stored; the plaintext is printed once at creation. JWT auth is unchanged.

**Scopes.** Every key has a scope:
- `read`: safe methods only (GET/HEAD/OPTIONS). Any POST/PUT/PATCH/DELETE (including `/auth/register`, `/staff`) returns `403 {"detail": "Read-only key"}` (the key is valid, so not 401).
- `write`: full manager access, as before.

The check is one app-wide dependency (`enforce_key_scope`, registered on `FastAPI(...)`), so new routes are covered automatically. No GET endpoint mutates data (CSV exports and audit/dashboard are pure reads); keep it that way, because the guard is purely method-based.

**Defaults (least privilege).** Keys minted by the CLI default to `read` (the Python helper `create_key()` keeps a `write` default for backward compatibility; the CLI always passes the scope); pass `--scope write` explicitly for a writer. Keys that existed before migration 0003 were backfilled with `write` (column `server_default 'write'`) so they keep working; downgrade them with `--set-scope`.

```
.venv/bin/python -m scripts.create_bot_key --shop-id 1 --name bot                 # scope read
.venv/bin/python -m scripts.create_bot_key --shop-id 1 --name bot --scope write
.venv/bin/python -m scripts.create_bot_key --set-scope fos_AbCd1234 read          # change scope
.venv/bin/python -m scripts.create_bot_key --revoke fos_AbCd1234
```

## Idempotent order creation
`POST /api/v1/orders` accepts an optional `Idempotency-Key` header, so a client can retry safely after a timeout or a lost response (the bot's retries, a double click, the same Telegram update delivered twice).

- **Key:** `Idempotency-Key: tg:{chat_id}:{message_id}` (e.g. `tg:-1001234567890:4567`; chat ids may be negative). Strict format, no leading zeros or whitespace. It must come from the message, never from the attempt: a retry reuses the same key. Stored in `orders.external_ref`, unique per shop (`uq_order_shop_external_ref`, partial index), together with a `v1:` SHA-256 fingerprint of the whole request (`orders.request_fingerprint`; item order, decimal scale and surrounding whitespace do not matter; see `app/services/idempotency.py`). Header only, there is no body field.
- **Codes:**
  - `201` new order.
  - `200` + `Idempotent-Replay: true`: same key and same request; the stored order is returned as it is now (any status, including cancelled/completed). Nothing is written, no audit row, no order number consumed.
  - `409` `{"code": "idempotency_conflict", "meta": {"order_id", "number"}}`: same key, different request; nothing is created.
  - `422` `{"code": "invalid_idempotency_key"}`: malformed or empty key.
  - `409` `idempotency_retry`: only if the winning row vanished three times in a row (practically impossible).
  - No header: unchanged legacy behaviour (web panel), no dedupe, columns stay NULL.
- **How it is atomic:** one `INSERT ... ON CONFLICT (shop_id, external_ref) WHERE external_ref IS NOT NULL DO NOTHING RETURNING id` claims the key before anything else is written; the winner fills customer, items, totals and the audit row in the same transaction, the loser reads the winner's committed row and compares fingerprints (never an exception or a 500). A failed request rolls its claim back, so the key is not consumed and a corrected retry works. This relies on the default READ COMMITTED isolation (a test guards it).
- **Defaults chosen** (open owner questions; each is a one-line change): an edited Telegram message (same key, different cart) is a 409, never an update; cancelling an order does not free its key; the key is header-only with code `idempotency_conflict`; keys of scope `read` still cannot `POST /orders` (403 `Read-only key`, the narrow `orders` scope is not built); orders created this way have no payments.
- Migration `0004` adds the columns, a CHECK that both are NULL or both set, and the index (no backfill; the downgrade drops stored keys). The non-concurrent index/CHECK take a short write lock on `orders`.

## Not done yet
Delivery module, analytics beyond the dashboard, settings, Poster integration, AI assistant, password reset, login rate-limiting, backups, deployment config.
