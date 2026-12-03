# API

The HTTP API served by `app/main.py`. Base URL in production: `https://api.nuronixis.com`. The live OpenAPI schema
is at `/docs`, `/redoc` and `/openapi.json`, behind the admin login (`app/modules/auth/routers/docs_routes.py`).

## 1. Response envelope

Every endpoint answers with the shapes in `app/core/api_response.py`.

```jsonc
// success: ok(data, message)
{ "success": true, "message": "Login successful.", "data": { ... } }

// paged list: paginated(items, count, offset, limit, message)
{ "success": true, "message": "…", "data": {
    "items": [ ... ],
    "pagination": { "count": 57, "offset": 20, "limit": 20, "has_next": true } } }

// error: any HTTPException or validation error (app/core/exception_handlers.py)
{ "success": false, "message": "Invalid username or password.", "errors": [ { "field": "body.email", "message": "…" } ] }
```

Exceptions to the envelope (not JSON `ApiResponse`): `GET /webhook` (plain-text challenge), SSE streams
(`…/stream`), file downloads (invoice PDFs, the product CSV export, Test Lab run JSON), OAuth callbacks (redirects), the docs pages, and
`POST /api/log/frontend`, which returns `{"ok": true}` (see [known-issues.md](known-issues.md)).

Status codes in use: `400` bad input, `401` not authenticated / bad token, `403` wrong role or scope, `404` not
found (also for another Page's records), `409` conflicts, `422` validation (including an unknown `sort` field),
`429` rate limit, `503` a dependency (e.g. Turnstile) is unavailable. Exceptions keep their headers
(`Retry-After`, `WWW-Authenticate`).

## 2. Authentication

| Caller | How it logs in | Token payload | Dependency |
|---|---|---|---|
| Super admin | `POST /api/auth/admin/login` `{email, password, turnstile_token?}` | `{email, type:"admin"}` | `get_current_admin` (role `super_admin`, else 403) |
| Manager | same admin login | `{email, type:"admin"}` | `get_current_manager` (role `manager`, else 403) |
| Page owner | `POST /api/auth/page/login` `{page_username, page_password, turnstile_token?}` | `{page_id, type:"page", session_epoch}` | `get_current_page` (epoch must match `pages.session_epoch`) |
| System Monitor / Bot Tester | access token `nxops_…` created in the console | — (SHA-256 lookup) | `ops_reader`, `system_reader`, `tester_caller`, `admin_only` in `app/modules/ops/routers/` |

- Logins return `{access_token, refresh_token, token_type:"bearer"}`; the admin login also returns `role`
  (`super_admin` or `manager`), which the frontend uses to pick the console view. Send `Authorization: Bearer <access_token>`.
- `POST /api/auth/refresh {refresh_token}` rotates the pair; the old refresh `jti` is revoked in Redis.
  `POST /api/auth/logout {refresh_token}` revokes it and always answers 200.
- A refresh token is refused as a bearer token (`token_use` must be `access`).
- Live streams (SSE) cannot send headers. The client first calls `POST …/stream-ticket` with its bearer token and
  gets a one-time ticket (one connection, 60 s, `app/integrations/stream_tickets.py`), then opens
  `GET …/stream?ticket=`. Notification streams accept only a ticket. Job-progress streams and the job-status routes
  (`/api/{page,admin}/jobs/{id}`) also still accept the legacy `?token=<access token>` (checked with
  `admin_from_query_token` / `page_from_query_token` in `app/core/auth.py`).
- A **QA** access token (`nxops_…`, scope `qa`) also passes `get_current_admin` / `get_current_page` /
  `get_current_manager` for reads (GET/HEAD/OPTIONS); writes are refused except the Bot Tester order/flag routes
  listed in `app/modules/ops/services/qa_access.py`.

Details and limits are in [security.md](security.md).

## 3. Server-side lists

Endpoints marked **Paged** below take `params: ListParams = Depends(list_params)` (`app/core/list_query.py`):

| Query | Rule |
|---|---|
| `offset` | `0 … 100000`, default 0 |
| `limit` | `1 … 100`, default 20 |
| `q` | search text, max 100 chars, matched with `ILIKE %q%` on the endpoint's columns |
| `sort` | one of the endpoint's allowed fields (its `*_SORTS` map in the repository); anything else → 422 |
| `order` | `asc` or `desc`; omitted = the endpoint's default direction |

They answer with `paginated(...)`. Tab and card counts come from the server too. Page 1 of a default view may be
served from `redis-cache` (`app/core/list_cache.py`). `tests/test_list_endpoints_guard.py` fails when a list
endpoint returns raw arrays or does its own paging.

## 4. Rate limits

| Where | Limit | Source |
|---|---|---|
| Admin and page login, `GET /api/site/meta-review` | `LOGIN_RATE_LIMIT`, default `5/15minutes` per IP | `app/core/rate_limiting.py` |
| Refresh, logout | `REFRESH_RATE_LIMIT`, default `30/minute` | same |
| Page product search | `SEARCH_RATE_LIMIT_PER_CUSTOMER` 60/min, `SEARCH_RATE_LIMIT_PER_IP` 120/min | same |
| Frontend log relay `POST /api/log/frontend` | `FRONTEND_LOG_RATE_LIMIT`, default `120/minute` | `app/main.py` |
| Failed `nxops_` token attempts | IP locked after repeated failures | `app/modules/ops/routers/ops.py` |
| nginx (production) | API 20 r/s burst 60; login 10 r/min burst 5; site 30 r/s | `nginx/default.conf` |

## 5. Webhooks and callbacks (public)

| Route | Caller | Notes |
|---|---|---|
| `GET /webhook` | Meta | Verification handshake (`hub.verify_token`) |
| `POST /webhook` | Meta | Signed with `X-Hub-Signature-256` (`META_APP_SECRET`); events queued on ARQ; 500 makes Meta redeliver when queuing failed |
| `GET /api/meta/oauth/callback` | Facebook Login | Binds a Facebook Page to the owner's `pages` row |
| `POST /api/meta/deauthorize`, `POST /api/meta/data-deletion`, `GET /api/meta/data-deletion-status` | Meta | Required Meta platform callbacks |
| `GET /api/google/oauth/callback` | Google | Stores the token, creates the spreadsheet, redirects to the panel |

## 6. Endpoint reference

Generated from the running app's routes (281 endpoints). **Auth**: `super admin`, `manager`, `page owner` = the
dependencies above; `admin / qa token` and `admin / tester·qa token` = the ops dependencies; `ticket/token in handler` = stream
ticket or `?token=` checked inside the handler; `public` = no login. **Paged** = takes `ListParams`. Handler paths are under
`app/modules/` unless they start with `app/`. Request and response bodies are in the OpenAPI schema at `/docs`.

When you add, remove or change an endpoint, update this table in the same PR.

### Auth (4)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| POST | `/api/auth/admin/login` | public |  | `auth/routers/auth_routes.py` | admin login |
| POST | `/api/auth/logout` | public |  | `auth/routers/auth_routes.py` | logout |
| POST | `/api/auth/page/login` | public |  | `auth/routers/auth_routes.py` | page login |
| POST | `/api/auth/refresh` | public |  | `auth/routers/auth_routes.py` | refresh tokens |

### Public site, Meta and Google callbacks (17)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| GET | `/api/google/oauth/callback` | public |  | `sheets/routers/google_routes.py` | oauth callback |
| POST | `/api/log/frontend` | public |  | `app/main.py` | Browser warnings/errors → Log Portal (logs/system/frontend/); errors |
| POST | `/api/meta/data-deletion` | public |  | `pages/routers/meta_public.py` | data deletion |
| GET | `/api/meta/data-deletion-status` | public |  | `pages/routers/meta_public.py` | data deletion status |
| POST | `/api/meta/deauthorize` | public |  | `pages/routers/meta_public.py` | deauthorize |
| GET | `/api/meta/oauth/callback` | public |  | `pages/routers/meta_public.py` | Always ends in a 302 back to the frontend; never carries tokens. |
| GET | `/api/site/branding` | public |  | `site/routers/site.py` | get branding |
| GET | `/api/site/home` | public |  | `site/routers/site.py` | home content |
| GET | `/api/site/legal/{doc}` | public |  | `site/routers/site.py` | get legal page |
| GET | `/api/site/meta-review` | public |  | `site/routers/site.py` | The demo sign-ins for the /meta-review guide (no password). Hidden from the API docs. |
| GET | `/docs` | admin (docs) |  | `auth/routers/docs_routes.py` | swagger ui |
| GET | `/health` | public |  | `app/main.py` | health check |
| GET | `/openapi.json` | admin (docs) |  | `auth/routers/docs_routes.py` | openapi schema |
| GET | `/redoc` | admin (docs) |  | `auth/routers/docs_routes.py` | redoc ui |
| GET | `/webhook` | public |  | `bot/routers/webhook.py` | Meta calls this once to activate the webhook; echo the challenge if |
| POST | `/webhook` | public |  | `bot/routers/webhook.py` | webhook receive |
| POST | `/webhook/test-message` | super admin |  | `bot/routers/webhook.py` | Development endpoint to simulate webhook messages without Meta. |

### Super admin (129)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| GET | `/api/admin/adaptive/overview` | super admin |  | `catalog/routers/admin_adaptive.py` | overview |
| GET | `/api/admin/adaptive/products` | super admin | yes | `catalog/routers/admin_adaptive.py` | One page of products: ?offset&limit&q&sort&order&page_id&status&tier. |
| POST | `/api/admin/adaptive/query-cache/clear` | super admin |  | `catalog/routers/admin_adaptive.py` | clear query cache |
| POST | `/api/admin/adaptive/reprocess` | super admin |  | `catalog/routers/admin_adaptive.py` | reprocess |
| GET | `/api/admin/ai-api` | super admin | yes | `admin/routers/admin_ai_api.py` | One page of keys: ?offset&limit&q&sort&order (sort: created_at, label, status, is_active). |
| POST | `/api/admin/ai-api` | super admin |  | `admin/routers/admin_ai_api.py` | create key |
| DELETE | `/api/admin/ai-api/errors` | super admin |  | `admin/routers/admin_ai_api.py` | clear ai errors |
| GET | `/api/admin/ai-api/errors` | super admin | yes | `admin/routers/admin_ai_api.py` | One page of grouped errors: ?offset&limit&q&sort&order (sort: last_seen, first_seen, count, kind). |
| GET | `/api/admin/ai-api/health` | super admin |  | `admin/routers/admin_ai_api.py` | ai health |
| DELETE | `/api/admin/ai-api/{credential_id}` | super admin |  | `admin/routers/admin_ai_api.py` | delete key |
| PUT | `/api/admin/ai-api/{credential_id}` | super admin |  | `admin/routers/admin_ai_api.py` | update key |
| POST | `/api/admin/ai-api/{credential_id}/activate` | super admin |  | `admin/routers/admin_ai_api.py` | activate key |
| POST | `/api/admin/ai-api/{credential_id}/check` | super admin |  | `admin/routers/admin_ai_api.py` | check key |
| POST | `/api/admin/ai-api/{credential_id}/deactivate` | super admin |  | `admin/routers/admin_ai_api.py` | deactivate key |
| GET | `/api/admin/attributes` | super admin |  | `catalog/routers/admin_attributes.py` | list attributes |
| POST | `/api/admin/attributes` | super admin |  | `catalog/routers/admin_attributes.py` | create attribute |
| DELETE | `/api/admin/attributes/{attribute_id}` | super admin |  | `catalog/routers/admin_attributes.py` | delete attribute |
| PUT | `/api/admin/attributes/{attribute_id}` | super admin |  | `catalog/routers/admin_attributes.py` | update attribute |
| GET | `/api/admin/bundle-packs` | super admin |  | `billing/routers/admin_bundle_pack.py` | list packs |
| POST | `/api/admin/bundle-packs` | super admin |  | `billing/routers/admin_bundle_pack.py` | create pack |
| GET | `/api/admin/bundle-packs/cost-preview` | super admin |  | `billing/routers/admin_bundle_pack.py` | Live worst-case cost/profit for values the admin is still typing into |
| GET | `/api/admin/bundle-packs/message-suggestion` | super admin |  | `billing/routers/admin_bundle_pack.py` | Suggest base_messages from the admin's own estimate of daily customer |
| DELETE | `/api/admin/bundle-packs/{pack_id}` | super admin |  | `billing/routers/admin_bundle_pack.py` | delete pack |
| GET | `/api/admin/bundle-packs/{pack_id}` | super admin |  | `billing/routers/admin_bundle_pack.py` | get pack |
| PATCH | `/api/admin/bundle-packs/{pack_id}` | super admin |  | `billing/routers/admin_bundle_pack.py` | update pack |
| GET | `/api/admin/deletion-requests` | super admin | yes | `admin/routers/admin_deletion_requests.py` | One page of the scheduled deletions: ?offset&limit&q&sort&order. `scheduled` counts all of them. |
| DELETE | `/api/admin/google` | super admin |  | `sheets/routers/google_routes.py` | admin google disconnect |
| GET | `/api/admin/google` | super admin |  | `sheets/routers/google_routes.py` | admin google |
| GET | `/api/admin/google/connect` | super admin |  | `sheets/routers/google_routes.py` | admin google connect |
| GET | `/api/admin/jobs/active` | super admin |  | `catalog/routers/job_tracking.py` | Return all pending/processing jobs, optionally filtered by page_id. |
| DELETE | `/api/admin/jobs/{job_id}` | super admin |  | `catalog/routers/job_tracking.py` | Delete a completed or failed job record (cleanup after dismiss). |
| GET | `/api/admin/jobs/{job_id}` | ticket/token in handler |  | `catalog/routers/job_tracking.py` | Get status of admin's job. Admin can view any job. |
| GET | `/api/admin/jobs/{job_id}/stream` | ticket/token in handler |  | `catalog/routers/job_tracking.py` | SSE stream of admin's job progress. |
| POST | `/api/admin/jobs/{job_id}/stream-ticket` | super admin |  | `catalog/routers/job_tracking.py` | issue admin stream ticket |
| GET | `/api/admin/manager-requests` | super admin | yes | `admin/routers/admin_managers.py` | One page of manager requests: ?offset&limit&q&sort&order&status. `pending` counts all waiting requests. |
| POST | `/api/admin/manager-requests/{request_id}/approve` | super admin |  | `admin/routers/admin_managers.py` | approve |
| POST | `/api/admin/manager-requests/{request_id}/reject` | super admin |  | `admin/routers/admin_managers.py` | reject |
| GET | `/api/admin/managers` | super admin | yes | `admin/routers/admin_managers.py` | One page of managers: ?offset&limit&q&sort&order&active (sort: created_at, full_name, email, is_active). |
| POST | `/api/admin/managers` | super admin |  | `admin/routers/admin_managers.py` | create manager |
| DELETE | `/api/admin/managers/{manager_id}` | super admin |  | `admin/routers/admin_managers.py` | delete manager |
| PUT | `/api/admin/managers/{manager_id}` | super admin |  | `admin/routers/admin_managers.py` | update manager |
| POST | `/api/admin/managers/{manager_id}/reset-password` | super admin |  | `admin/routers/admin_managers.py` | reset password |
| GET | `/api/admin/me` | super admin |  | `admin/routers/admin.py` | admin me |
| GET | `/api/admin/metrics/ttfv` | super admin |  | `admin/routers/admin.py` | Time-to-first-value — for each page, how long between page.created_at |
| DELETE | `/api/admin/notifications` | super admin |  | `admin/routers/notification_routes.py` | delete all |
| GET | `/api/admin/notifications` | super admin |  | `admin/routers/notification_routes.py` | list notifications |
| POST | `/api/admin/notifications/delete` | super admin |  | `admin/routers/notification_routes.py` | delete selected |
| POST | `/api/admin/notifications/read` | super admin |  | `admin/routers/notification_routes.py` | mark read |
| GET | `/api/admin/notifications/stream` | ticket/token in handler |  | `admin/routers/notification_routes.py` | stream |
| POST | `/api/admin/notifications/stream-ticket` | super admin |  | `admin/routers/notification_routes.py` | issue stream ticket |
| GET | `/api/admin/notifications/summary` | super admin |  | `admin/routers/notification_routes.py` | summary |
| DELETE | `/api/admin/notifications/{notification_id}` | super admin |  | `admin/routers/notification_routes.py` | delete one |
| POST | `/api/admin/ops/cleanup` | super admin |  | `ops/routers/admin_ops.py` | Trim logs now (app side) and ask the host helper to clear Docker build |
| DELETE | `/api/admin/ops/errors/{error_id}` | super admin |  | `ops/routers/admin_ops.py` | dismiss error |
| PUT | `/api/admin/ops/settings` | super admin |  | `ops/routers/admin_ops.py` | update settings |
| GET | `/api/admin/ops/test-runs/{run_id}/log` | super admin |  | `ops/routers/admin_ops.py` | The raw log of a test run. It can be downloaded ONCE: the file is deleted as soon as it has been sent |
| GET | `/api/admin/ops/tokens` | super admin |  | `ops/routers/admin_ops.py` | list tokens |
| POST | `/api/admin/ops/tokens` | super admin |  | `ops/routers/admin_ops.py` | create token |
| DELETE | `/api/admin/ops/tokens/{token_id}` | super admin |  | `ops/routers/admin_ops.py` | delete token |
| GET | `/api/admin/ops/tokens/{token_id}/access-log` | super admin |  | `ops/routers/admin_ops.py` | token access log |
| POST | `/api/admin/ops/tokens/{token_id}/regenerate` | super admin |  | `ops/routers/admin_ops.py` | regenerate token |
| POST | `/api/admin/ops/tokens/{token_id}/revoke` | super admin |  | `ops/routers/admin_ops.py` | revoke token |
| GET | `/api/admin/overview` | super admin |  | `admin/routers/admin_overview.py` | overview |
| GET | `/api/admin/pages` | super admin | yes | `admin/routers/admin.py` | One page of Pages: ?offset&limit&q&sort&order&meta&manager_id (sort: created_at, page_name, |
| POST | `/api/admin/pages` | super admin |  | `admin/routers/admin.py` | register page |
| GET | `/api/admin/pages/options` | super admin | yes | `admin/routers/admin.py` | page options |
| GET | `/api/admin/pages/stats` | super admin |  | `admin/routers/admin.py` | page stats |
| POST | `/api/admin/pages/subscription/lifecycle-sweep` | super admin |  | `billing/routers/admin_page_account.py` | S6.M14 / M15 — manual trigger for the daily subscription lifecycle |
| GET | `/api/admin/pages/subscriptions` | super admin | yes | `billing/routers/admin_page_account.py` | One page of Pages with their subscription snapshot: ?offset&limit&q&sort&order&state. |
| GET | `/api/admin/pages/subscriptions/expiring-soon` | super admin |  | `billing/routers/admin_page_account.py` | Pages whose subscription lapses within `days` — the admin's call list. |
| GET | `/api/admin/pages/subscriptions/pending-wipe` | super admin |  | `billing/routers/admin_page_account.py` | N9 — pages in grace and when the nightly sweep will delete their data. |
| DELETE | `/api/admin/pages/{page_id:uuid}` | super admin |  | `admin/routers/admin.py` | delete page |
| GET | `/api/admin/pages/{page_id:uuid}` | super admin |  | `admin/routers/admin.py` | Full admin snapshot of a page — basics, subscription + bundle pack, |
| GET | `/api/admin/pages/{page_id}/account` | super admin |  | `billing/routers/admin_page_account.py` | get account |
| PUT | `/api/admin/pages/{page_id}/bot` | super admin |  | `admin/routers/admin.py` | The admin's own entry in the bot off-list. Turning it off silences the bot for every customer of the |
| GET | `/api/admin/pages/{page_id}/costs/summary` | super admin |  | `billing/routers/admin_page_account.py` | Total / max / min / avg product cost for the page's CURRENT |
| DELETE | `/api/admin/pages/{page_id}/customers/{psid}/data` | super admin |  | `customers/routers/admin_customers.py` | Erase the customer's orders still in the system, conversation data and waiting lists. |
| POST | `/api/admin/pages/{page_id}/delete-permission` | super admin |  | `billing/routers/admin_page_account.py` | Toggle the owner's hard-delete button. Off by default; admin turns it |
| DELETE | `/api/admin/pages/{page_id}/failed-products` | super admin |  | `catalog/routers/admin_failed_products.py` | clear failed |
| GET | `/api/admin/pages/{page_id}/failed-products` | super admin | yes | `catalog/routers/admin_failed_products.py` | One page of failed product rows: ?offset&limit&q&sort&order (sort: created_at, product_name). |
| DELETE | `/api/admin/pages/{page_id}/failed-products/{fp_id}` | super admin |  | `catalog/routers/admin_failed_products.py` | delete failed |
| PUT | `/api/admin/pages/{page_id}/manager` | super admin |  | `admin/routers/admin_managers.py` | reassign page |
| GET | `/api/admin/pages/{page_id}/meta-data` | super admin |  | `admin/routers/admin.py` | What Meta itself says about the Page, read live: Page, token, webhook subscription, Messenger settings. |
| POST | `/api/admin/pages/{page_id}/meta-data/refresh-subscription` | super admin |  | `admin/routers/admin.py` | Subscribe the Page to the webhook events again (real Meta call), then read everything back. |
| POST | `/api/admin/pages/{page_id}/meta/disconnect` | super admin |  | `admin/routers/admin.py` | Unsubscribe the page from the webhook (best effort) and erase its stored |
| GET | `/api/admin/pages/{page_id}/products` | super admin | yes | `catalog/routers/admin_product_costs.py` | One page of a Page's products WITH costs: ?offset&limit&q&sort&order (sort: created_at, product_name, |
| GET | `/api/admin/pages/{page_id}/products/summary` | super admin |  | `catalog/routers/admin_product_costs.py` | Admin views cost summary for a page. |
| POST | `/api/admin/pages/{page_id}/products/upload` | super admin |  | `admin/routers/admin.py` | REMOVED: Admin CSV product upload. |
| GET | `/api/admin/pages/{page_id}/purchases` | super admin | yes | `billing/routers/admin_page_account.py` | One page of the Page's purchases: ?offset&limit&q&sort&order (sort: created_at, amount). |
| GET | `/api/admin/pages/{page_id}/purchases/{purchase_id}/invoice.pdf` | super admin |  | `billing/routers/admin_page_account.py` | S6.M5 — admin download of a PDF invoice for any page's purchase. |
| POST | `/api/admin/pages/{page_id}/reset-password` | super admin |  | `admin/routers/admin.py` | S2.M2 (pivoted) — admin generates a fresh password for a page, |
| POST | `/api/admin/pages/{page_id}/subscription` | super admin |  | `billing/routers/admin_page_account.py` | S6.M10 — attach a BundlePack to a page. Full replace per Appendix F.4: |
| GET | `/api/admin/pages/{page_id}/subscription-history` | super admin |  | `billing/routers/admin_page_account.py` | Period-grouped history for one page. Same payload shape the merchant |
| GET | `/api/admin/pages/{page_id}/token-info` | super admin |  | `admin/routers/admin.py` | Read-only: inspect the stored Meta access token via Meta's debug_token API. |
| POST | `/api/admin/pages/{page_id}/topup` | super admin |  | `billing/routers/admin_page_account.py` | Add messages to the page's current period. Messages only — see |
| GET | `/api/admin/pages/{page_id}/topup/cost-preview` | super admin |  | `billing/routers/admin_page_account.py` | Real cost for a proposed top-up, computed live as the admin types a |
| GET | `/api/admin/pages/{page_id}/webhook-health` | super admin |  | `admin/routers/admin.py` | S4.M2 — is the page currently subscribed to Meta's 'messages' webhook? |
| POST | `/api/admin/product-uploads/approve-all` | super admin |  | `catalog/routers/admin_product_upload.py` | Approve every submission of one Page that matches the search (all of them when `q` is empty), |
| POST | `/api/admin/product-uploads/bulk-approve` | super admin |  | `catalog/routers/admin_product_upload.py` | Bulk approve products in 'requested' status. |
| POST | `/api/admin/product-uploads/groups/approve` | super admin |  | `catalog/routers/admin_product_upload.py` | Approve every variant of one product that is awaiting review, in a single job. |
| POST | `/api/admin/product-uploads/groups/reject` | super admin |  | `catalog/routers/admin_product_upload.py` | Reject every variant of one product that is awaiting review. The owner can fix and resubmit. |
| GET | `/api/admin/product-uploads/pending` | super admin | yes | `catalog/routers/admin_product_upload.py` | One page of products awaiting admin review (review_status='submitted'), newest activity first. |
| GET | `/api/admin/product-uploads/pending-groups` | super admin | yes | `catalog/routers/admin_product_upload.py` | One page of PRODUCTS awaiting review (each with its variants and short code): |
| GET | `/api/admin/product-uploads/pending-pages` | super admin | yes | `catalog/routers/admin_product_upload.py` | One page of the Pages that have submissions awaiting review, with how many products each: ?q&offset&limit. |
| GET | `/api/admin/product-uploads/{upload_id}` | super admin |  | `catalog/routers/admin_product_upload.py` | View full details of a product pending review. |
| POST | `/api/admin/product-uploads/{upload_id}/approve` | super admin |  | `catalog/routers/admin_product_upload.py` | Approve a product: enqueue enrichment → review_status goes live on completion. |
| POST | `/api/admin/product-uploads/{upload_id}/reject` | super admin |  | `catalog/routers/admin_product_upload.py` | Reject a product with a reason. Page owner can fix and re-request review. |
| POST | `/api/admin/products/bulk` | super admin |  | `admin/routers/admin.py` | S3.M2 — bulk delete / activate (stock=1) / deactivate (stock=0) |
| GET | `/api/admin/schedulers` | super admin |  | `ops/routers/admin_schedulers.py` | Every schedule: the jobs (kind daily: you set the time; kind auto: fixed system timing), `redis`, every |
| PUT | `/api/admin/schedulers/{key}` | super admin |  | `ops/routers/admin_schedulers.py` | update job |
| POST | `/api/admin/schedulers/{key}/run` | super admin |  | `ops/routers/admin_schedulers.py` | run job |
| GET | `/api/admin/server-config` | super admin |  | `billing/routers/admin_server_config.py` | get server config |
| PUT | `/api/admin/site/company` | super admin |  | `site/routers/site.py` | update company |
| GET | `/api/admin/site/faqs` | super admin |  | `site/routers/site.py` | list faqs |
| POST | `/api/admin/site/faqs` | super admin |  | `site/routers/site.py` | create faq |
| POST | `/api/admin/site/faqs/order` | super admin |  | `site/routers/site.py` | reorder faqs |
| DELETE | `/api/admin/site/faqs/{faq_id}` | super admin |  | `site/routers/site.py` | delete faq |
| PUT | `/api/admin/site/faqs/{faq_id}` | super admin |  | `site/routers/site.py` | update faq |
| DELETE | `/api/admin/site/legal/{doc}` | super admin |  | `site/routers/site.py` | reset legal page |
| PUT | `/api/admin/site/legal/{doc}` | super admin |  | `site/routers/site.py` | update legal page |
| GET | `/api/admin/site/offer` | super admin |  | `site/routers/site.py` | get offer |
| PUT | `/api/admin/site/offer` | super admin |  | `site/routers/site.py` | save offer |
| GET | `/api/admin/site/reviews` | super admin |  | `site/routers/site.py` | list reviews |
| PUT | `/api/admin/site/reviews/switch` | super admin |  | `site/routers/site.py` | switch reviews |
| DELETE | `/api/admin/site/reviews/{review_id}` | super admin |  | `site/routers/site.py` | delete review |
| GET | `/api/admin/site/reviews/{review_id}` | super admin |  | `site/routers/site.py` | get review |
| PUT | `/api/admin/site/reviews/{review_id}` | super admin |  | `site/routers/site.py` | fix review |
| POST | `/api/admin/site/reviews/{review_id}/status` | super admin |  | `site/routers/site.py` | review status |
| GET | `/api/admin/upload-status/{job_id}` | super admin |  | `admin/routers/admin.py` | REMOVED: Check legacy CSV upload job status. |

### Admin webhook events (1)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| GET | `/admin/webhook/events` | super admin |  | `bot/routers/webhook.py` | Admin endpoint to view webhook event history. |

### Inventory (1)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| POST | `/api/inventory/adjust/{product_id}` | super admin |  | `customers/routers/admin_inventory.py` | Manual stock adjustment (admin only). |

### Manager (23)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| GET | `/api/manager/me` | manager |  | `admin/routers/manager_panel.py` | me |
| PUT | `/api/manager/me` | manager |  | `admin/routers/manager_panel.py` | update me |
| POST | `/api/manager/me/password` | manager |  | `admin/routers/manager_panel.py` | change password |
| DELETE | `/api/manager/notifications` | manager |  | `admin/routers/notification_routes.py` | delete all |
| GET | `/api/manager/notifications` | manager |  | `admin/routers/notification_routes.py` | list notifications |
| POST | `/api/manager/notifications/delete` | manager |  | `admin/routers/notification_routes.py` | delete selected |
| POST | `/api/manager/notifications/read` | manager |  | `admin/routers/notification_routes.py` | mark read |
| GET | `/api/manager/notifications/stream` | ticket/token in handler |  | `admin/routers/notification_routes.py` | stream |
| POST | `/api/manager/notifications/stream-ticket` | manager |  | `admin/routers/notification_routes.py` | issue stream ticket |
| GET | `/api/manager/notifications/summary` | manager |  | `admin/routers/notification_routes.py` | summary |
| DELETE | `/api/manager/notifications/{notification_id}` | manager |  | `admin/routers/notification_routes.py` | delete one |
| GET | `/api/manager/packages` | manager |  | `admin/routers/manager_panel.py` | packages |
| GET | `/api/manager/pages` | manager | yes | `admin/routers/manager_panel.py` | The manager's own Pages, one page at a time (?offset&limit&q&sort&order&meta). |
| POST | `/api/manager/pages` | manager |  | `admin/routers/manager_panel.py` | register page |
| GET | `/api/manager/pages/{page_id}` | manager |  | `admin/routers/manager_panel.py` | page detail |
| PUT | `/api/manager/pages/{page_id}/bot` | manager |  | `admin/routers/manager_panel.py` | The manager's own entry in the bot off-list, for one of the manager's own pages. |
| GET | `/api/manager/pages/{page_id}/connection` | manager |  | `admin/routers/manager_panel.py` | Live check that the Page is connected to Meta (the same check as the admin's "Check Status", without |
| GET | `/api/manager/pages/{page_id}/meta-data` | manager |  | `admin/routers/manager_panel.py` | The same live Meta check the super admin has (what Meta itself says about the Page), for an own Page. |
| POST | `/api/manager/pages/{page_id}/meta-data/refresh-subscription` | manager |  | `admin/routers/manager_panel.py` | Subscribe the own Page to the webhook events again (real Meta call), then read everything back. |
| GET | `/api/manager/pages/{page_id}/products` | manager | yes | `admin/routers/manager_panel.py` | page products |
| POST | `/api/manager/pages/{page_id}/requests` | manager |  | `admin/routers/manager_panel.py` | create request |
| GET | `/api/manager/requests` | manager | yes | `admin/routers/manager_panel.py` | One page of this manager's requests, newest first (?status, ?page_id narrow it). |
| DELETE | `/api/manager/requests/{request_id}` | manager |  | `admin/routers/manager_panel.py` | Cancel a pending request, or delete a rejected one. Both remove it. |

### Page owner (85)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| GET | `/api/page/attributes` | page owner |  | `catalog/routers/page_attributes.py` | list attributes |
| GET | `/api/page/bot` | page owner |  | `pages/routers/page_bot.py` | get bot |
| PUT | `/api/page/bot` | page owner |  | `pages/routers/page_bot.py` | set bot |
| GET | `/api/page/bundle-packs` | page owner |  | `billing/routers/page_subscription.py` | list available packs |
| GET | `/api/page/business-info` | page owner |  | `pages/routers/page.py` | get business info |
| PUT | `/api/page/business-info` | page owner |  | `pages/routers/page.py` | update business info |
| GET | `/api/page/business-info/status` | page owner |  | `pages/routers/page_business_profile.py` | Quick check: is business profile complete? |
| GET | `/api/page/business-info/types` | page owner |  | `pages/routers/page_business_profile.py` | Predefined business type catalogue for the multi-select UI (page owner only). |
| POST | `/api/page/cache/clear` | page owner |  | `pages/routers/page_live_products.py` | clear my cache |
| GET | `/api/page/cache/stats` | page owner |  | `pages/routers/page_live_products.py` | get my cache stats |
| GET | `/api/page/dashboard` | page owner |  | `pages/routers/page.py` | The shop home: products, orders, messages and notifications in one short summary. |
| DELETE | `/api/page/google` | page owner |  | `sheets/routers/google_routes.py` | page google disconnect |
| GET | `/api/page/google` | page owner |  | `sheets/routers/google_routes.py` | page google |
| POST | `/api/page/google/clear-confirmed` | page owner |  | `sheets/routers/google_routes.py` | clear confirmed |
| GET | `/api/page/google/connect` | page owner |  | `sheets/routers/google_routes.py` | page google connect |
| GET | `/api/page/handoffs` | page owner |  | `customers/routers/page_handoffs.py` | list handoffs |
| DELETE | `/api/page/handoffs/{handoff_id}` | page owner |  | `customers/routers/page_handoffs.py` | done |
| GET | `/api/page/inbox` | page owner |  | `pages/routers/page_inbox.py` | Customers of the last 24 hours, each with `rules_on`: the rules that are on for them. |
| DELETE | `/api/page/inbox/{psid}` | page owner |  | `pages/routers/page_inbox.py` | Delete everything about this customer except their orders; their next message starts fresh. |
| GET | `/api/page/inbox/{psid}` | page owner |  | `pages/routers/page_inbox.py` | The conversation, with `rules`: Slow replies, Stop replies and Waiting for you, each on or off. |
| POST | `/api/page/inbox/{psid}/reply` | page owner |  | `pages/routers/page_inbox.py` | reply |
| POST | `/api/page/inbox/{psid}/rules/{key}` | page owner |  | `pages/routers/page_inbox.py` | Switch one rule on or off for this customer: slow (Slow replies), stop (Stop replies, 10 minutes), |
| POST | `/api/page/inbox/{psid}/seen` | page owner |  | `pages/routers/page_inbox.py` | The owner opened the conversation: Messenger shows the customer their messages were seen. |
| POST | `/api/page/inbox/{psid}/typing` | page owner |  | `pages/routers/page_inbox.py` | The owner is typing (on: true) or stopped (on: false): Messenger shows the customer "typing…". |
| GET | `/api/page/inventory/snapshot` | page owner |  | `pages/routers/page_live_products.py` | get inventory snapshot |
| GET | `/api/page/jobs/latest` | page owner |  | `catalog/routers/job_tracking.py` | Get the most recent job for this page owner. |
| GET | `/api/page/jobs/{job_id:uuid}` | ticket/token in handler |  | `catalog/routers/job_tracking.py` | Get status of page owner's job. |
| GET | `/api/page/jobs/{job_id}/stream` | ticket/token in handler |  | `catalog/routers/job_tracking.py` | SSE stream of page owner's job progress. |
| POST | `/api/page/jobs/{job_id}/stream-ticket` | page owner |  | `catalog/routers/job_tracking.py` | issue page stream ticket |
| GET | `/api/page/journey` | page owner |  | `site/routers/site.py` | my journey |
| GET | `/api/page/me` | page owner |  | `pages/routers/page.py` | page me |
| GET | `/api/page/me/account` | page owner |  | `pages/routers/page.py` | Page-owner account information. |
| DELETE | `/api/page/me/delete-request` | page owner |  | `pages/routers/page.py` | cancel delete request |
| GET | `/api/page/me/delete-request` | page owner |  | `pages/routers/page.py` | my delete request |
| POST | `/api/page/me/delete-request` | page owner |  | `pages/routers/page.py` | Ask to delete the Page and all of its data. It is removed within 24 hours. |
| POST | `/api/page/meta/disconnect` | page owner |  | `pages/routers/page.py` | Owner disconnects their Facebook Page (unsubscribe + erase credentials). |
| POST | `/api/page/meta/oauth/select` | page owner |  | `pages/routers/page.py` | meta oauth select |
| GET | `/api/page/meta/oauth/selection` | page owner |  | `pages/routers/page.py` | Pages the owner can choose from after logging in (no tokens). |
| GET | `/api/page/meta/oauth/start` | page owner |  | `pages/routers/page.py` | URL of Meta's login dialog; the frontend sends the browser there. |
| DELETE | `/api/page/notifications` | page owner |  | `admin/routers/notification_routes.py` | delete all |
| GET | `/api/page/notifications` | page owner |  | `admin/routers/notification_routes.py` | list notifications |
| POST | `/api/page/notifications/delete` | page owner |  | `admin/routers/notification_routes.py` | delete selected |
| POST | `/api/page/notifications/read` | page owner |  | `admin/routers/notification_routes.py` | mark read |
| GET | `/api/page/notifications/stream` | ticket/token in handler |  | `admin/routers/notification_routes.py` | stream |
| POST | `/api/page/notifications/stream-ticket` | page owner |  | `admin/routers/notification_routes.py` | issue stream ticket |
| GET | `/api/page/notifications/summary` | page owner |  | `admin/routers/notification_routes.py` | summary |
| DELETE | `/api/page/notifications/{notification_id}` | page owner |  | `admin/routers/notification_routes.py` | delete one |
| GET | `/api/page/orders` | page owner | yes | `pages/routers/page_orders.py` | One page of OrderGroups: ?offset&limit&q&sort&order&status. With `status`, only groups with at |
| POST | `/api/page/orders/sync-sheet` | page owner |  | `sheets/routers/google_routes.py` | sync sheet |
| POST | `/api/page/orders/{order_id}/approve` | page owner |  | `pages/routers/page_orders.py` | Approve one section under an OrderGroup. It stays as `confirmed` until the daily order export |
| POST | `/api/page/orders/{order_id}/cancel` | page owner |  | `pages/routers/page_orders.py` | Cancel one section that is not approved yet. Its reserved stock goes back; it stays (as cancelled) |
| POST | `/api/page/orders/{order_id}/mark-payment-correction` | page owner |  | `pages/routers/page_orders.py` | Group-level action: clears payment on the OrderGroup, flips every |
| DELETE | `/api/page/products` | page owner |  | `pages/routers/page_live_products.py` | delete all products |
| GET | `/api/page/products` | page owner | yes | `pages/routers/page_live_products.py` | One page of the calling page's option rows (?offset&limit&q&sort&order; sort: created_at, product_name, |
| GET | `/api/page/products` | page owner |  | `catalog/routers/page_products.py` | Page operator views their own products (costs are hidden). |
| GET | `/api/page/products/groups` | page owner | yes | `pages/routers/page_live_products.py` | One page of PRODUCTS (a product with its options is one item): ?offset&limit&q&sort&order&selling. |
| DELETE | `/api/page/products/{product_id}` | page owner |  | `pages/routers/page_live_products.py` | delete product |
| DELETE | `/api/page/products/{product_id}` | page owner |  | `catalog/routers/page_products.py` | Hard-delete a product. Gated by the admin-controlled delete_button_enabled |
| GET | `/api/page/products/{product_id}` | page owner |  | `catalog/routers/page_products.py` | Page operator views product details (costs hidden). |
| POST | `/api/page/products/{product_id}/merge` | page owner |  | `catalog/routers/page_products.py` | S7.M2 — overlay new upload data onto an existing live product. |
| PATCH | `/api/page/products/{product_id}/price-stock` | page owner |  | `pages/routers/page_live_products.py` | update product price stock |
| PATCH | `/api/page/products/{product_id}/selling` | page owner |  | `catalog/routers/page_products.py` | Continue / hold a product. Hold hides it from the bot entirely |
| GET | `/api/page/purchases` | page owner | yes | `billing/routers/page_purchases.py` | One page of the owner's purchases: ?offset&limit&q&sort&order (sort: created_at, amount). |
| GET | `/api/page/purchases/{purchase_id}/invoice.pdf` | page owner |  | `billing/routers/page_purchases.py` | download my invoice |
| GET | `/api/page/review` | page owner |  | `site/routers/site.py` | my review |
| PUT | `/api/page/review` | page owner |  | `site/routers/site.py` | save my review |
| DELETE | `/api/page/review/photo` | page owner |  | `site/routers/site.py` | remove review photo |
| POST | `/api/page/review/photo` | page owner |  | `site/routers/site.py` | upload review photo |
| POST | `/api/page/search` | page owner |  | `pages/routers/page_live_products.py` | search products |
| GET | `/api/page/subscription` | page owner |  | `billing/routers/page_subscription.py` | get my subscription |
| GET | `/api/page/subscription-alerts` | page owner |  | `billing/routers/page_subscription.py` | Banner state for the owner dashboard — expiry / low-balance / paused. |
| GET | `/api/page/subscription-history` | page owner |  | `billing/routers/page_subscription.py` | Period-grouped history for the signed-in page. Identical payload to the |
| GET | `/api/page/uploads` | page owner |  | `catalog/routers/page_product_upload.py` | List all products for this page (all statuses). |
| POST | `/api/page/uploads` | page owner |  | `catalog/routers/page_product_upload.py` | Upload a product, or a product with several variants. Every row lands as review_status='pending'. |
| POST | `/api/page/uploads/bulk-submit` | page owner |  | `catalog/routers/page_product_upload.py` | Bulk send pending products for review. |
| POST | `/api/page/uploads/csv` | page owner |  | `catalog/routers/page_product_upload.py` | Bulk upload products from CSV. Each row lands as pending. |
| GET | `/api/page/uploads/csv-template` | page owner |  | `catalog/routers/page_product_upload.py` | An empty CSV to fill in: only the column names — product name, link, category, description, one column per |
| GET | `/api/page/uploads/queue` | page owner | yes | `catalog/routers/page_product_upload.py` | The upload queue, one PRODUCT per item (a product with its variants): ?offset&limit&q&status. Products with a |
| DELETE | `/api/page/uploads/{product_id}` | page owner |  | `catalog/routers/page_product_upload.py` | Delete a pending or rejected product. Live or requested products cannot be deleted here. |
| GET | `/api/page/uploads/{product_id}` | page owner |  | `catalog/routers/page_product_upload.py` | Get details of a product including review status and rejection reason. |
| PATCH | `/api/page/uploads/{product_id}` | page owner |  | `catalog/routers/page_product_upload.py` | Edit a pending or rejected product. |
| DELETE | `/api/page/uploads/{product_id}/group` | page owner |  | `catalog/routers/page_product_upload.py` | Delete a whole product (every variant not live or being processed). |
| PUT | `/api/page/uploads/{product_id}/group` | page owner |  | `catalog/routers/page_product_upload.py` | Save a whole product from the edit panel. product_id is any variant row of it. Renaming it to another |
| POST | `/api/page/uploads/{product_id}/submit-for-review` | page owner |  | `catalog/routers/page_product_upload.py` | Send a product for admin review (pending → requested). |
| GET | `/api/page/welcome-offer` | page owner |  | `site/routers/site.py` | my welcome offer |

### System Monitor and Bot Tester (21)

| Method | Path | Auth | Paged | Handler | Summary |
|---|---|---|---|---|---|
| GET | `/api/ops` | admin / qa token |  | `ops/routers/ops.py` | What this API offers this caller — a starting point for a token holder. |
| GET | `/api/ops/errors` | admin / qa token | yes | `ops/routers/ops.py` | One page of error groups: ?offset&limit&q&sort&order&source&hours. |
| GET | `/api/ops/errors/{error_id}` | admin / qa token |  | `ops/routers/ops.py` | get error |
| GET | `/api/ops/health` | admin / qa token |  | `ops/routers/ops.py` | get health |
| GET | `/api/ops/logs` | admin / qa token |  | `ops/routers/ops.py` | get logs |
| GET | `/api/ops/metrics` | admin / qa token |  | `ops/routers/ops.py` | get metrics |
| GET | `/api/ops/report` | admin / qa token |  | `ops/routers/ops.py` | get report |
| GET | `/api/ops/storage` | admin / qa token |  | `ops/routers/ops.py` | get storage |
| POST | `/api/ops/tester/approve` | admin / tester·qa token |  | `ops/routers/tester.py` | Confirm a TEST customer's order as the Page owner would, and return the exact message the |
| POST | `/api/ops/tester/ask` | admin / tester·qa token |  | `ops/routers/tester.py` | ask |
| DELETE | `/api/ops/tester/data` | admin (ops) |  | `ops/routers/tester.py` | Manual delete: remove every test customer's data now (admin only). |
| POST | `/api/ops/tester/load` | admin / tester·qa token |  | `ops/routers/tester_lab.py` | Simulate many customers at once on the test Page. The first call (confirm=false) only returns the |
| GET | `/api/ops/tester/pages` | admin / tester·qa token |  | `ops/routers/tester.py` | Find a page by name to get its id. Returns only the id, the name and how |
| PUT | `/api/ops/tester/pages/{page_id}/orders` | admin / tester·qa token |  | `ops/routers/tester.py` | Allow or forbid test customers to create orders on this Page. The admin may do it for any Page; |
| GET | `/api/ops/tester/products` | admin / tester·qa token |  | `ops/routers/tester.py` | Read-only list of what the bot can sell on this Page, to build realistic test messages: |
| GET | `/api/ops/tester/runs` | admin / tester·qa token |  | `ops/routers/tester_lab.py` | list runs |
| GET | `/api/ops/tester/runs/{run_id}` | admin / tester·qa token |  | `ops/routers/tester_lab.py` | get run |
| POST | `/api/ops/tester/runs/{run_id}/stop` | admin / tester·qa token |  | `ops/routers/tester_lab.py` | stop run |
| POST | `/api/ops/tester/scenario` | admin / tester·qa token |  | `ops/routers/tester.py` | Run several customer messages in one conversation, in order, and return the whole transcript |
| GET | `/api/ops/version` | admin / qa token |  | `ops/routers/ops.py` | get version |
| GET | `/api/ops/workers` | admin / qa token |  | `ops/routers/ops.py` | get workers |
