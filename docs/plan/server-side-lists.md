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
| 2 | Frontend foundation: `useServerTable`, `DataTable`, query keys | done |
| 3 | Pilot: admin Pages, then page Products (grouped by parent) | done |
| 4 | Remaining tables | done, with the exceptions below |
| 5 | Redis cache module, `redis-cache` service, hit-rate logging | done (needs the compose change applied) |
| 6 | Guard rails: tests against browser-side paging | done |

## 6. What was converted

Server-side page, search and sort (`useServerTable` + `DataTable`, or a screen-specific list on `fetchList`):
admin Pages, Page accounts (purchases, failed products), Products and costs, product review queue, Managers,
Manager requests, Deletion requests, Subscriptions (with per-state counts), Bundle packs (sort, status filter and
counts now on the server), Adaptive pipeline products, System monitor errors, manager panel (Pages, Requests,
a Page's products), page panel (My Products, Orders with tab counts, Upload queue with slot use and "send all"
chosen by the server).

**Kept as they are, on purpose** (bounded by design, not tables that grow with the shop):

| Screen | Why |
|---|---|
| System monitor: Logs | A time-window tail read from files; the server filters (`q`, level, source) and caps the lines. |
| Messages (inbox) | Redis keeps at most 50 customers per Page for 24 hours (`live_inbox.MAX_CUSTOMERS`). |
| Waiting for you | Live handoff alerts, each ends after 24 hours. |
| AI keys, AI problems, Attributes, Schedulers, Ops tokens | Admin configuration lists of a few rows; AI problems are grouped by kind and kept 14 days. |

Two behaviour changes worth knowing: the Orders tab "Needs review" is now oldest-first by creation time (the
Messenger-window countdown was computed in the browser per row), and sort/active filter on Bundle packs now apply
to every page instead of only the page on screen.

## 7. Redis list cache: what is cached

| Endpoint | Key part | Invalidated by |
|---|---|---|
| `/api/page/products/groups` (page 1, no search) | shop id, selling filter, sort, limit | every product write (`search_cache.invalidate_page` also bumps the list version) + 30 s TTL |
| `/api/admin/pages/stats` | `admin` | Page register / delete + 30 s TTL |
| `/api/admin/pages/options` (picker, no search) | `admin`, limit | Page register / delete + 60 s TTL |

Hit rate: `list_cache.stats()` (shared by all workers, in Redis) and an INFO log line every 200 lookups per process.
Switch off with `LIST_CACHE_ENABLED=false`; point elsewhere with `LIST_CACHE_URL` (default `redis://redis-cache:6379/0`).
The `redis-cache` service is in `docker-compose.yml`; until it runs, every list answers from Postgres.

## 8. Guard rails

- Backend: `tests/test_list_endpoints_guard.py` fails when a router declares its own `offset`/`limit`
  (use `ListParams` + `paginate()`); exceptions are listed with a reason in the test.
- Frontend: `src/lib/serverSideLists.test.js` (runs in `npm test`) fails on `limit` of 200 or more, `(0, 1000)`
  style loads, `slice((page - 1) ...)`, `PER_PAGE` and `skip=`; exceptions are listed with a reason in the test.
