# Server-side lists: pagination, search, sort, skeletons, Redis

Rule: **no table loads all its rows into the browser.** Every table asks the server for one page at a
time; search and sort run on the server; the first page of the default view is cached in Redis.

## 1. Contract

Request: `GET <list endpoint>?offset=0&limit=20&q=shirt&sort=created_at&order=desc&<filters>`

| Param | Rule |
|---|---|
| `offset` | 0..100000 |
| `limit` | 1..100, default 20 (the UI offers 20 / 50 / 100) |
| `q` | trimmed, max 100 chars, case-insensitive "contains" on the endpoint's text columns |
| `sort` | one of the endpoint's allowed fields, else 422 |
| `order` | `asc` or `desc`; the endpoint picks its default |

Response (existing `paginated()` shape, unchanged):

```json
{ "success": true, "message": "...",
  "data": { "items": [ ... ],
            "pagination": { "count": 134, "offset": 20, "limit": 20, "has_next": true } } }
```

`count` is the real total of rows matching `q` and the filters. Code: `app/core/list_query.py`
(`list_params`, `search`, `sorted_by`, `paginate`), tests: `tests/test_list_query.py`.

Search matches `lower(col) LIKE '%term%'`, so it uses the existing `lower(...) gin_trgm_ops` index style
(see `ix_products_name_trgm`). Tables that can grow large get an index when they are converted. Small
tables (pages, managers, admins) do not need one.

Schema changes in this repo are **not** Alembic migrations (`alembic/versions` is empty). Indexes go into
`create_indexes()` in `app/bootstrap/postgres.py`, idempotent, run on every startup.

## 2. Audit: backend

**Fake or missing totals.** These return a plain `ok(rows)` with no total, so the UI cannot page them:

| Endpoint | Function |
|---|---|
| `/api/page/products` | `page_live_products.list_products`: takes `skip` (not `offset`) and reports `count = len(page)`, so `has_next` is always false. It is registered before `page_products.list_my_products` (main.py:120 vs 127), which is therefore shadowed. |
| `/api/page/uploads` | `page_product_upload.list_products` |
| `/api/admin/pages/{id}/products` | `admin_product_costs.list_products_admin` |
| `/api/manager/pages/{id}/products` | `manager_panel.page_products` |
| `/api/admin/product-uploads/pending` | `admin_product_upload.list_pending_submissions` |
| `/api/admin/product-uploads/pending-groups` | `list_pending_groups`: loads every group, then slices in Python |
| `/api/ops/logs`, `/api/ops/errors`, `/api/admin/ai-api/errors` | log and error lists |
| `/api/ops/tester/pages`, `/products`, `/runs` | tester lab lists |

**No paging at all** (return every row): admin `GET /pages`, `/managers`, `/manager-requests`,
deletion-requests list, manager panel `/pages` and `/requests`, billing `/subscriptions`
(every page plus its subscription), `/subscriptions/expiring-soon`, `/subscriptions/pending-wipe`,
ops tokens, and the schedulers, AI keys and attributes lists (the last three are small, bounded lists).

**Already correct `paginated()`**: bundle packs (has search), purchases (admin and page), webhook events,
adaptive products, failed products. These only need `q`/`sort` moved onto the shared helpers.

Only 3 of the 19 `offset`/`limit` endpoints accept a search term today.

## 3. Audit: frontend (browser-side paging, filtering or full loads)

- `usePageProducts.js` fetches `fetchPageProducts(0, 1000)`; `usePageProductsScreen.js` groups, filters and slices it.
- `useProductManagement.js` filters and slices the upload queue (`PER_PAGE`).
- `useProductReview.js` and `AdminProductUploadReviewParts.jsx` filter and slice uploads and pages.
- `PageOrders.jsx` filters orders in a `useMemo`.
- `Pages.jsx`, `AdminSubscriptions.jsx` filter full lists in the browser.
- Tables still to review one by one: `Managers`, `ManagerRequests`, `DeletionRequests`, `PageAccounts`,
  `BundlePacks`, `AdminProductsList`, `ProductsList`, `Dashboard`, `CatalogPage`, `UploadQueue`, and the
  SystemMonitor tabs (`Errors`, `Logs`, `Schedulers`, `Tokens`, `Workers`, `Storage`, `Server`, `Overview`).
- Precedent already in the repo: `useNotificationsPage.js` sends `q`, `offset` and `limit` to the server.
  `useServerTable` generalizes it.

## 4. Redis cache rules

- Cache only: the first page of the default view (no `q`), the total count, and small reference lists.
  Arbitrary search results are too varied to be worth caching; they rely on indexes.
- Key = `nuronixis:list:v1:<endpoint>:<role>:<shop id>:<version>:<hash of filters>`. The role and shop id
  come from the authenticated user, never from request parameters.
- Invalidation: a per-shop version counter is bumped on every write that changes the list. The version is
  part of the key, so old entries are never read again and expire by TTL. Same idea as `search_cache`.
- A dedicated `redis-cache` service (`maxmemory 256mb`, `allkeys-lru`, no persistence). The main Redis
  holds the ARQ job queue and must never evict.
- If Redis is down the endpoint answers from Postgres. A cache failure must never fail a request.

## 5. Phases

| # | Phase | Status |
|---|---|---|
| 0 | Audit | done (this file) |
| 1 | Backend foundation: `list_query.py` and tests | done |
| 2 | Frontend foundation: `useServerTable`, `DataTable`, query keys | next |
| 3 | Pilot: admin Pages, then page Products (grouped by parent) | |
| 4 | Remaining tables, one feature branch each | |
| 5 | Redis cache module, `redis-cache` service, hit-rate logging | |
| 6 | Guard rails: CI check against browser-side paging | |
