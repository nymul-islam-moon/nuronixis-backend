# Security

How the backend authenticates callers, decides what they may do, and protects secrets and customer data. Never
put a real secret into this file, the code, a log or a commit.

## 1. Accounts and roles

| Account | Stored in | Logs in with | Reaches |
|---|---|---|---|
| Super admin | `admins` row, role `super_admin` | email + password | `/api/admin/*`, `/admin/webhook/*`, `/api/ops/*`, API docs |
| Manager | `admins` row, role `manager` | email + password (same login route) | `/api/manager/*` only |
| Page owner | `pages.page_username` / `page_password_hash` | username + password | `/api/page/*` for its own Page only |
| Access token | `ops_tokens` (SHA-256 only) | `Authorization: Bearer nxops_…` | Scope `tester`: Bot Tester. Scope `qa`: Bot Tester + read-only panel API + System Monitor |

- The super admin is created/overwritten from `ADMIN_EMAIL` / `ADMIN_PASSWORD` (and `ADMIN_NAME`) on every API
  start (`app/bootstrap/admin.py`). Managers are created by the super admin (`admin/services/manager_service.py`).
- Generated passwords (Page register/reset, manager create/reset) come from `core/auth.generate_password`
  (12 chars, no look-alike characters).
- Passwords are hashed with bcrypt (`core/auth.hash_password`; only the first 72 bytes count).

## 2. Tokens (`app/core/auth.py`)

- HS256 JWTs signed with `SECRET_KEY`. It has no default: the app refuses to start unless it is set to a random value
  of at least 32 characters that is not the old public placeholder (`app/core/settings.py`). Access token: `ACCESS_TOKEN_EXPIRE_MINUTES` (default 1440). Refresh token:
  `REFRESH_TOKEN_EXPIRE_DAYS` (default 7), carries a `jti`.
- Every protected route checks `token_use == "access"` and the expected `type` (`admin` or `page`), so a refresh
  token never works as a bearer token.
- Refresh rotates the pair and revokes the old `jti` in Redis (`integrations/token_revocation.py`); if Redis is down
  an in-process set is the fallback. Logout revokes the refresh token.
- Page tokens carry `session_epoch`; bumping `pages.session_epoch` (admin password reset) kills every session of
  that Page.
- Admin/manager tokens are re-checked against the `admins` row on each request (missing or `is_active=false` → 401;
  wrong role → 403).
- Live streams (SSE) use a one-time stream ticket (`POST …/stream-ticket` → `?ticket=`, valid for one connection
  for 60 s, `integrations/stream_tickets.py`), so access tokens stay out of URLs and proxy logs. Job-progress streams
  and job-status routes still accept the legacy `?token=` (`admin_from_query_token`, `page_from_query_token`).

## 3. Authorization rules

- `/api/admin/*` → `get_current_admin` refuses managers (403). `/api/manager/*` → `get_current_manager` refuses the
  super admin. `/api/page/*` → `get_current_page`.
- Page scoping: every page route reads `page.id` from the token, never from the request. Records of another Page are
  answered as not found (see `customers/services/order_review.py`).
- Managers only see and act on Pages they registered (`pages.manager_id`).
- QA tokens (`ops/services/qa_access.py`): GET/HEAD/OPTIONS on the panel APIs (not the token list); writes only to the
  Bot Tester order and flag routes, and only for test customers (PSID `test-…`). Tester tokens reach only
  `/api/ops/tester/*`. Tokens live 1, 3, 6, 12 or 24 hours and are bound to one Page.
- The bot only answers when `pages.llm_enabled` is true and `pages.bot_off_by` is empty.

## 4. Abuse protection

- slowapi limits on Redis (`core/rate_limiting.py`): login `5/15minutes` per IP, refresh/logout `30/minute`,
  product search per customer and per IP, frontend log relay `120/minute`. Failed `nxops_` attempts lock the IP.
- nginx per-IP limits (`nginx/default.conf`), `client_max_body_size 10M`.
- Cloudflare Turnstile on admin and page login when `TURNSTILE_SECRET_KEY` is set (`auth/services/human_check.py`);
  off when empty (local development).
- List endpoints cap `limit` at 100, `offset` at 100 000 and search text at 100 chars (`core/list_query.py`).

## 5. Webhooks and external callbacks

- `POST /webhook` verifies `X-Hub-Signature-256` with `META_APP_SECRET`. The check is skipped only when `DEV_MODE`
  is set **and** `META_APP_SECRET` is empty; that bypass is logged as a warning. Never set `DEV_MODE` in production.
- `GET /webhook` answers the challenge only when `hub.verify_token` equals `META_WEBHOOK_VERIFY_TOKEN`.
- Meta OAuth: the `pages` row id travels only through Redis state, never through the browser; tokens never appear
  in URLs or logs (`pages/services/meta_oauth_service.py`). Google OAuth tokens never reach the browser
  (`sheets/services/google_connect_service.py`).

## 6. Secrets

- All secrets come from the environment (`.env` on the server, never committed; `.gitignore` excludes it). Agents
  must never edit `.env` (see [`AGENTS.md`](../AGENTS.md)).
- Meta page access tokens, Meta app secrets and OpenAI keys are stored with `EncryptedText`
  (`core/secret_box.py`: Fernet, stored as `enc:v1:…`) using `META_CREDENTIALS_KEY`.
  - On startup, plain-text Meta credentials are encrypted (`bootstrap/credentials.py`).
  - Without the key, Meta credentials are stored as plain text with a warning; OpenAI keys refuse to be saved.
  - A missing key with encrypted rows, or a wrong key, fails loudly. A lost key cannot be recovered: reconnect each
    Page's Meta credentials and re-enter the AI keys. Key rotation is not automated.
- OpenAI keys live in the database (`ai_credentials`), not in `.env`; only the last 4 characters (`key_hint`) are
  ever returned by the API (`integrations/ai_key_store.py`).
- Access tokens (`nxops_…`) are shown once; only the SHA-256 is stored.

## 7. Customer data and privacy

- The bot's chat memory is in `redis-chat` only (no disk), 24 h TTL (`integrations/chat_memory.py`); the Privacy
  Policy reads that constant.
- The Maintenance job deletes a customer's cart, session, webhook records and ended waits 24 h after their last
  message; orders leave through the daily export to Google Sheets.
- `DELETE /api/admin/pages/{id}/customers/{psid}/data` erases one customer (`customers/services/customer_erasure.py`);
  Meta data-deletion requests are handled by `POST /api/meta/data-deletion`.
- Logs pass through `log_portal.redact()`: bearer and `nxops_` tokens, `sk-` and `EAA…` keys, password/secret/token
  fields and long digit runs (PSIDs) are masked before reaching disk.

## 8. Network exposure

- The API port is bound to `127.0.0.1` (`BACKEND_BIND_ADDR`); uvicorn trusts `X-Forwarded-For` from anyone
  (`--forwarded-allow-ips=*`), which is safe only while nginx is the only way in. Never bind it to `0.0.0.0` on a
  public server.
- Postgres is bound to `127.0.0.1:55432`. CORS allows only `CORS_ORIGINS`.
- API docs are not public: `/docs`, `/redoc`, `/openapi.json` require the admin login.

## 9. Known security concerns

Tracked with impact in [known-issues.md](known-issues.md): the JWT decode error log that includes a token prefix, and the demo sign-ins served by
`GET /api/site/meta-review` from passwords kept in the source.

## 10. Repository protection (GitHub ruleset)

Set in GitHub → Settings → Rules → Rulesets, not in code. Ruleset name: **Protect develop and production**, active.

- Targets: `develop` and `production`.
- Blocks deletion and force pushes.
- Requires a pull request before merging: 0 required approvals, conversations resolved, merge commits only.
- Requires these status checks from GitHub Actions to pass: `checks` and `tests`.
- Direct pushes to `develop` are refused. Checked on 2026-12-04 with an empty test commit, which was rejected.
