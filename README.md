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
`alembic`, `python -m scripts.create_shop` and `python -m scripts.create_bot_key` import the app settings, so they need `SECRET_KEY` (any value of at least 32 characters; it is not used by them) together with `DATABASE_URL`, even for `--help`. This matters when you run them from your own computer against another database (for example the guide's no-shell fallback): set both variables for that command.
API docs: http://127.0.0.1:8000/docs (hidden when `DOCS_ENABLED=false`)

## The core chain
Order → stock → payment/expense → profit → dashboard, from one source of truth (`app/services/finance.py`).
- Stock is deducted when an order enters **in progress**, returned on **cancel**. Every change is a row in `stock_movements`; products are row-locked so concurrent orders cannot oversell.
- Revenue is recognised when an order is **completed**. Cash received, receivables and expenses are separate figures.
- Profit = revenue − COGS − florist commissions − write-offs − operating expenses. COGS uses a cost snapshot taken at deduction time (moving-average cost).
- Money is `NUMERIC(12,2)` / `Decimal`, serialised as strings.

## Multi-tenancy & access
Every table carries `shop_id`; every query filters by the caller's shop (cross-shop access returns 404). Roles: owner, manager (full), florist (orders, stock view and write-offs, customers; no stock arrivals), courier (own deliveries only). Cost and staff data are management-only, see "Pilot hardening". Writes are recorded in `audit_log`.

## Bot service keys
A per-shop service key lets the Telegram bot call the API as that shop (the shop comes from the key, never from the request). Send it as `X-API-Key: fos_...` (or `Authorization: Bearer fos_...`). Keys act as a per-shop service user (`bot-<shop>@telegram.invalid`, role manager, no password login). Only the sha256 is stored; the plaintext is printed once at creation. JWT auth is unchanged.

**Scopes.** Every key has a scope:
- `read`: safe methods only (GET/HEAD/OPTIONS). Any POST/PUT/PATCH/DELETE (including `/auth/register`, `/staff`) returns `403 {"detail": "Read-only key"}` (the key is valid, so not 401).
- `reports`: only `GET /api/v1/dashboard` and `GET /api/v1/finance/summary`; every other route and method returns `403 {"detail": "Key scope does not allow this endpoint"}`. See "Pilot hardening".
- `write`: full manager access, as before.

The check is one app-wide dependency (`enforce_key_scope`, registered on `FastAPI(...)`), so new routes are covered automatically. No GET endpoint mutates data (CSV exports and audit/dashboard are pure reads); keep it that way, because the guard is purely method-based.

**Defaults (least privilege).** Keys minted by the CLI default to `reports` (the Python helper `create_key()` keeps a `write` default for backward compatibility; the CLI always passes the scope); pass `--scope read` or `--scope write` explicitly for those. Keys that existed before migration 0003 were backfilled with `write` (column `server_default 'write'`) so they keep working; downgrade them with `--set-scope`.

```
.venv/bin/python -m scripts.create_bot_key --shop-id 1 --name bot                 # scope reports
.venv/bin/python -m scripts.create_bot_key --shop-id 1 --name bot --scope read
.venv/bin/python -m scripts.create_bot_key --shop-id 1 --name bot --scope write
.venv/bin/python -m scripts.create_bot_key --set-scope fos_AbCd1234 reports       # change scope (read|write|reports)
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

## Pilot hardening
What a deployment must do before a real shop uses it (migration `0005` is required: `alembic upgrade head`).

**Roles and cost data.** Only owner and manager receive cost and staff data:
- `GET /staff` is owner/manager only (403 for florist and courier).
- For florist and courier, `cost_price` (products), `unit_cost` (stock movements and order items) are returned as `null` (the keys stay, so clients keep parsing). Product and order CSV exports, expenses, finance, dashboard and audit were already management-only.
- Cost changes are owner/manager only (owner decision). `POST /products/{id}/arrival` carries the purchase price and moves the product's moving-average `cost_price`, so it returns 403 for florist and courier; a florist who receives stock asks a manager to record it. Florists also cannot set an order item's `unit_cost` (`POST /orders`, `PATCH /orders/{id}` return 403 if an item carries a non-null `unit_cost`; item costs are otherwise a snapshot of the product's stored cost). Products can only be created by owner/manager, and `PATCH /products/{id}` never accepts `cost_price`. A florist can still create orders and write stock off (`POST /products/{id}/writeoff`): a write-off is valued at the stored cost and never changes it.
- `GET /api/v1/staff/directory` (owner, manager, florist; courier gets 403) returns only `[{id, full_name, role}]` for the active florists and couriers of the caller's shop: the order-form assignee pick-lists, without email, commission or flags. The web UI hides cost columns for florists and loads these lists from it.

**Reports key (for the Telegram `/panel_report`).** Mint with `python -m scripts.create_bot_key --shop-id N --name bot` (default scope `reports`). Such a key can call only `GET /api/v1/dashboard` and `GET /api/v1/finance/summary` (matched on the route, fail closed); the bot calls only `/dashboard`. For a `reports` key the dashboard also leaves out `recent_orders` (customer names and phones) and nulls `cost_price` in `low_stock`; the bot does not read either. Migration 0005 only widens the CHECK on `api_keys.scope`, existing keys are unchanged. Downgrading 0005 revokes any `reports` keys (it never turns them into active `read` keys).

**Owner provisioning (`scripts/create_shop.py`).** Creates a shop and its owner when registration is closed:
```
FLORAOS_OWNER_PASSWORD='...' .venv/bin/python -m scripts.create_shop \
    --shop-name "Roses Bishkek" --owner-name "Aigul Asanova" --email owner@example.com
```
The password comes from `FLORAOS_OWNER_PASSWORD` or a hidden prompt (asked twice), never from an argument, and is never printed. Same validation as `/auth/register`; refuses an existing email or shop name (`--allow-same-shop-name` to override); writes the same audit row; prints only the shop id and the owner's id/email.

**Registration switch.** `REGISTRATION_ENABLED` (default `true` so dev, tests and the demo work). With `false`, `POST /auth/register` answers `403` ("Registration is disabled..."). Production should set it to `false`. The app logs a WARNING at startup while registration is enabled, another if `SECRET_KEY` is shorter than 32 characters (generate with `openssl rand -hex 32`), and another if it looks like a documentation placeholder (contains `change-me` or `generate-with`, or equals the old `.env.example` value); the key itself is never logged. A missing `SECRET_KEY` stops the app; the error names the field but does not echo `DATABASE_URL` or any other input.

**Login rate limit.** Failed logins (wrong password, unknown email, inactive user) are counted per normalised email and per client IP: by default 5 failures per 15 minutes (`LOGIN_MAX_FAILURES_PER_EMAIL`, `LOGIN_MAX_FAILURES_PER_IP`, `LOGIN_WINDOW_SECONDS`). Beyond that `POST /auth/login` answers `429` with `Retry-After` (seconds) without checking the password, so a correct password does not reveal itself while blocked. A successful login clears the email's counter; the IP counter only expires with time (so one valid account cannot be used to reset it). Wrong-email and wrong-password answers stay identical (`401 Invalid email or password`).
Limits of this implementation (`app/ratelimit.py`): the counters live in the memory of one process, so they are lost on restart and not shared between workers or hosts (N workers allow about N times the limit); it is a brake on guessing, not a complete defence. `X-Forwarded-For` is ignored unless `TRUST_FORWARDED_FOR=true`; enable that only behind exactly one reverse proxy you control (the last header entry is used). This holds only because the server is started with `uvicorn ... --no-proxy-headers` (as in `render.yaml`): without that flag uvicorn itself trusts `X-Forwarded-For` from 127.0.0.1 and rewrites the client address before the app sees it, so a spoofed header dodged the per-IP limit on a local run (reproduced and fixed 2026-11-05). With `--no-proxy-headers` and `TRUST_FORWARDED_FOR=false`, behind a proxy (Render) all clients share the proxy's address, so the per-IP counter locks everyone together: five wrong logins from anyone block all logins for the window. That is the documented limit (guide, section 2); the per-email limit still works per account. For several workers use a proxy-level limit or a shared store.

## Deploying on Render
`render.yaml` is a Render Blueprint (web service + PostgreSQL). The full step-by-step guide (env var table, first deploy, creating the pilot shop, frontend, CORS, bot key, smoke test, backups, rollback) is `docs/render-deploy-guide.md` in the FloraOS workspace, and `ops/smoke_deployed.py` is the production smoke test. Backend specifics:
- `DATABASE_URL` may be `postgres://...` or `postgresql://...` (what hosts hand out): it is rewritten to `postgresql+psycopg2://` in `app/config.py`, and Alembic uses the same setting. An explicit driver is left alone.
- `CORS_ORIGINS`: comma-separated exact frontend origins, e.g. `https://panel.example.com` (no path; a trailing slash is stripped). The default is the dev origin only; `*` logs a startup warning.
- `GET /health` is constant (liveness); `GET /health/ready` also runs `SELECT 1` and answers `503 {"status":"unavailable","database":"error"}` when the database does not answer. Point the platform health check at `/health/ready`.
- `DOCS_ENABLED=false` removes `/docs`, `/redoc` and `/openapi.json` (404). Default `true` for dev. Production: `false`.
- Production also needs `REGISTRATION_ENABLED=false`, a 32+ character `SECRET_KEY` (not a placeholder), and a single instance with one uvicorn worker (the login limiter is in-process). Start command: `alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port $PORT --no-proxy-headers`.
- Unhandled database errors are logged with a traceback but the engine uses `hide_parameters=True`, so SQL parameters (phones, emails, password hashes) are not part of the logged text.

## Not done yet
Delivery module, analytics beyond the dashboard, settings, Poster integration, AI assistant, password reset, a shared (multi-worker) login rate limit, scheduled backups.
