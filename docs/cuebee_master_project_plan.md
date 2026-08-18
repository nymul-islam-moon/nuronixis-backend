# CueBee — Master Project Plan (v5 — 2026-08-14)

Single source of truth. Supersedes `project-blueprint.md` and folds in the learning roadmap (`/Projects/Python/CueBeeTest/docs/learning-roadmap.html`).

- **Goal (one line):** end customer messages a merchant's Facebook page and the bot returns the correct product with the correct answer in the customer's language.
- **Business model (one line):** 100K merchants at modest per-seat profit, not 10K at a large one.
- **v5 shift — OpenAI-only. There is no local LLM in this system.**
  1. **Accuracy is non-negotiable.** Target 100%. Every LLM call goes to OpenAI because its accuracy is proven on our workload.
  2. **No local LLM. Not now, not later.** No Ollama container, no vLLM, no Qwen / Gemma / Llama in the codebase, no "dormant contingency". The plan is OpenAI. Full stop.
  3. **Bad / time-passing users are handled by gates first, then OpenAI.** Section 7 spells out the guardrails (message-balance, `bot_enabled`, trust-score, per-PSID rate limit, time-passer counter) — all deterministic, zero LLM cost. What survives the gates costs ~$0.00003–$0.00008 per OpenAI call, which is trivial.
  4. **Every OpenAI call is cached (`IntentCache` exact + embedding).** The cheapest classify is one we never make.
  5. **Circuit breaker on OpenAI:** timeouts > 2s or 3 consecutive errors → 60s open → cached deterministic reply in the customer's language ("we're catching up, please try again"). No local fallback exists.

---

## Table of contents

0. Progress ledger (updated on every merge)
1. Non-negotiables
2. Architecture
3. Dead code inventory (delete before the replacement lands)
4. What we keep and why
5. Error handling matrix (every failure mode, every user type)
6. Concurrency and scale plan for large user load
7. Bad-user / time-passer handling (via OpenAI + guardrails)
8. Git-flow discipline (per milestone)
9. Roadmap — organized by system section (S1 → S18)
10. Learning roadmap integration (from `learning-roadmap.html`)
11. What we deliberately do NOT do
12. The three-source response router (products / business / unnecessary)
13. Appendices

---

## 0. Progress ledger

**Update rule (mandatory):** every merge to `develop` that closes a milestone or ships a fix records here in the same commit. This is the single source of truth for "what's done, what's next".

### Currently active
- **Full-plan batch execution** (user directive Aug 2026): implementing remaining S2–S18 milestones back-to-back without per-milestone user testing. User will smoke-test at the end and open `fix/<slug>` branches for any regressions. S1 verification deferred into the end-of-batch smoke test.
- **S8 COD flow (M9-M12) fully closed 2026-08-17** on top of the S8-CLEANUP teardown. Full end-to-end path: customer messages "I want X" → bot sends payment methods + form template (M9) → customer replies with filled form → Order created in `awaiting_admin_review` (M10, now idempotent per M1) → **page owner** sees `/page/pending-orders` with Meta-window countdown → Approve / Reject with mandatory note (M11) → customer receives Bangla notification if window still open (M12). **Completed sections: S0, S2, S3, S4 (M5 partial), S5, S6, S7, S8-CLEANUP, S8 (M1, M9-M12).** Remaining S8: M2 cart cron (deprecated by C6 — should be removed), M3 order status notify, M6-M8 conversation history / entity slots / context injection. Suggested next arc: **S9 webhook infrastructure** (M1 dedup, M2 ARQ queue, M3 circuit breaker) — those unblock the rest of the bot flow work.
- **Order-review relocation 2026-08-17** — `fix/orders-move-to-page-panel` (backend + frontend). S8.M11's pending-order queue was shipped as an admin surface (`/admin/orders/*` + `/admin/pending-orders`); moved wholesale to the page-owner panel (`/api/page/orders/*` + `/page/pending-orders`). Rationale: each merchant reviews their own orders — no global admin bottleneck, no cross-tenant leak surface. Deleted `admin_orders.py`; `order_review.py` service now scopes every mutation by `page_id` (an order on a different page 404s). Dropped `Order.reviewed_by_admin_id` FK (redundant — `page_id` on the row identifies who acted). Frontend: renamed `AdminPendingOrders.jsx` → `PagePendingOrders.jsx`, sidebar link moved from admin Content group into page-owner Manage group. **Requires DB reset.**
- **S8 restructured 2026-08-17** — added S8.M9–M12 (COD delivery-charge-first order flow) + a new **S8-CLEANUP** subsection (C1–C6) that tears down the whole per-customer state layer: opt-in tracking, trust score + `bot_enabled`, language lock-in (moot — replies are always Bangla per section 1), per-PSID rate limit, admin customers search, and finally the `CustomerProfile` table itself. Orders become self-describing (name / phone / address / payment metadata snapshotted inline). `ConversationSession.last_message_at` is the sole per-conversation datum kept — required by S4.M4 for Meta 24-h compliance.

### Session log — 2026-08-18

Shipped today (subscription-catalog cleanup — combined C2 fully + C1/C4 as far as ordering allows):
- `chore/S6-legacy-catalogs-teardown` (backend + frontend) — single cross-repo branch that folds S6.C1, S6.C2, S6.C4 into one merge; S6.C3 correctly deferred (gated on S6.M15 running clean). **S6.C2 complete:** `TopUpRequest` model + repo + service + `admin_top_up_request` / `page_top_up_request` routers + Pydantic schemas + main.py wiring all deleted (`/openapi.json` shows zero top-up paths). **S6.C1 partial:** admin CRUD routers for the 3 legacy SKUs (`admin_server_tier` / `admin_product_pack` / `admin_message_pack`), `page_catalog` router, three `*_service` files, and `bootstrap/legacy_skus.py` (+ its wiring) deleted. **Deliberately kept** — `server_tier_repo` / `product_pack_repo` / `message_pack_repo` + the three model classes + `PageAccount.server_tier_id` FK + `sku_price_history_service`, because `purchase_service` still resolves grants through them until S6.M10 lands the BundlePack-assignment endpoint. Plan's C1 test ("fresh install boots without the 3 old tables") therefore does **not** pass yet; models drop with M10 in a follow-up chore. **S6.C4 partial:** deleted `ServerAccessTiers.jsx`, `ProductPacks.jsx`, `MessagePacks.jsx`, `AdminTopUpRequests.jsx`, `PageTopUpRequests.jsx`; removed matching routes from `App.jsx`, sidebar entries ("Product Packs", "Top-up Requests", "Request Top-up"), and every legacy API client from `src/api.js` (`serverTierApi` / `productPackApi` / `messagePackApi` / `fetchPageServerTiers|ProductPacks|MessagePacks` / all 5 top-up helpers / unused `recordPurchase`). Rewrote `PageAccounts.jsx`: dropped the `PurchaseModal` (SKU-typed) + "Record Purchase" button + all three SKU-list queries. The "show current BundlePack summary" panel from the plan's C4 spec is **NOT** added — it needs `PageAccount.bundle_pack_id`, which S6.M10 will introduce; adding it now would be speculative UI on a missing FK. `vite build` green. `grep` for every removed symbol returns zero hits. **Requires DB reset** (drops `top_up_requests`).

### Session log — 2026-08-17

Shipped 2026-08-17, merged to `develop`, not yet smoke-tested by user:
- `feature/S7.M2-duplicate-detection` (backend + frontend) — page owner adding a product whose name already exists on the page now gets a merge prompt instead of silently creating a second draft. Backend adds `GET /api/page/uploads/check-duplicate?name=…` (returns matching live Product OR active ProductUpload) and `POST /api/page/products/{id}/merge` (overlays non-null fields onto an existing live product; product_name preserved as the match key). Frontend `ProductManagement.jsx` intercepts the submit, calls the check, and opens a modal with three actions: **Merge into live product** (calls the merge endpoint), **Edit existing draft** (loads the matching draft/rejected upload into the form via the existing edit path), or **Create as new anyway** (bypasses the check and creates the second draft). Zero schema change → no docker rebuild.
- `fix/admin-reset-password-modal` (frontend) — admin Pages row's "Reset Password" replaces the native browser `confirm()` with a styled `ResetPasswordConfirmModal` mirroring `DeleteModal` (amber warning icon, cancel + primary buttons, inline error state). Success still hands off to the existing new-password display modal.
- `feature/S7.M3-batch-resubmit` (frontend-only; backend already accepted rejected in `POST /api/page/uploads/bulk-submit`) — status filter chips with live counts, per-row checkboxes on submittable rows, sticky "Submit N selected" bar. Rejected → fix → batch-resubmit in a few clicks.
- `feature/S7.M4-upload-cost-preview` (backend + frontend) — Gate G4. New `POST /api/page/uploads/estimate-cost` (page-owner) reuses the tiktoken estimator per-row and returns per-item + aggregate token / USD / BDT + skipped[]. Frontend routes every submit-for-review path (per-row Submit, sticky "Submit N selected", "Send All Valid") through a cost-preview modal that shows totals + per-item breakdown + skipped strip, then submits on confirm.
- `feature/S7.M5-csv-async-enrichment` (backend + frontend) — CSV upload now enqueues via ARQ. New `csv_import_worker.import_csv_rows_task` walks each row in the worker container, creates a draft ProductUpload, and updates JobTracker slot-by-slot. Router pre-parses rows (fast) into a serialisable list, seeds JobTracker with synthetic `csv-row-N` slot ids, and returns `{job_id, total_rows, parse_errors}` immediately. Frontend consumes the shared SSE stream and renders a per-row progress bar next to the CSV upload widget. Reuses the S7.M1 `cuebee-arq-worker` container — no new services needed, but the worker needs a restart to pick up the new task registration.
- `fix/orders-move-to-page-panel` (backend + frontend) — S8.M11 pending-order queue moved from admin to page-owner. Backend: deleted `admin_orders.py`, added page-scoped `/api/page/orders/pending`, `/{id}/approve`, `/{id}/reject` on the page-owner router, dropped `Order.reviewed_by_admin_id` FK, service functions renamed to `*_for_page` and gated by page ownership. Frontend: renamed `AdminPendingOrders.jsx` → `PagePendingOrders.jsx`, repointed API calls, moved sidebar link to page-owner Manage group. **Requires DB reset** (Order column drop).
- `feature/S8.M1-idempotent-order-create` (backend) — unique constraint `uq_orders_page_psid_txn` on `orders(page_id, psid, transaction_id)`. Messenger form path pre-checks via new `orders.find_by_txn` and, on duplicate, acks the customer with "we already have this order" instead of racing the DB. `IntegrityError` on concurrent inserts is caught as safety belt with the same ack. Nullable `transaction_id` (non-form draft path) is exempt from the constraint by Postgres NULL semantics. **Requires DB reset** (new unique constraint).
- `feature/S9.M1-webhook-dedup` (backend) — Redis SET NX EX (24 h TTL) on Meta `message.mid` gives exactly-once webhook ingest. New `app/integrations/redis_dedup.py` (`claim_mid` — reuses S7.M1 arq pool, no new connection). Webhook handler guards `background_tasks.add_task` + `recent_messages.add` behind the claim; duplicates increment `dropped_duplicates` in the 200 response body for observability. Signature validation + audit-log path (`process_webhook_payload`) still run so we retain the "we saw the duplicate" audit trail. No schema change.
- `feature/S9.M2-webhook-arq-queue` (backend) — `POST /webhook` no longer runs the intent cascade in FastAPI BackgroundTasks. New `modules/bot/services/webhook_worker.py::process_webhook_event_task` is enqueued via `pool.enqueue_job("process_webhook_event_task", event, page_id)`; the arq-worker container picks it up and runs the existing `process_messaging_event` (self-managed SessionLocal, no new session plumbing). Registered in `worker_settings.py`. Response body gains `enqueued: N`. Dedup still runs BEFORE enqueue so a Meta redelivery doesn't fan out to the worker. `/webhook/test-message` (dev-only) stays on BackgroundTasks; a follow-up `chore/S9-remove-inline-webhook-processing` branch will remove that path once the queue is proven stable. **Requires arq-worker restart** to pick up the new task registration.
- `feature/S9.M3-openai-circuit-breaker` (backend) — new `core/circuit_breaker.py` (generic CircuitBreaker + `CircuitOpenError`, thread-safe, half-open on cool-down elapse) + `integrations/openai_client.py::openai_breaker` singleton + `call_openai(fn)` wrapper + `get_client_with_timeout()` helper (2 s per-call timeout to match the plan's rule). Bot's `classify_intent` LLM call routes through `call_openai`; on `CircuitOpenError` returns a new marker intent `system_backoff` (source `circuit_open`). Messenger has a new short-circuit branch that serves a Bangla "একটু ব্যস্ত আছি" deterministic reply and skips downstream LLM calls entirely. After 3 consecutive OpenAI failures the breaker opens for 60 s; a probe call after cool-down decides re-open vs full close. Other OpenAI call sites (enrichment / embedding / adaptive-search) still use the raw client — they're admin-triggered and can raise; migrate on demand. No schema change; no worker restart (breaker is per-process in-memory).

**Subscription plan locked 2026-08-18 (M6 shipped to feature branch, rest pending).** Four admin-managed BundlePacks: Trial ৳800 / 2d, Starter ৳6,000 / 30d, Growth ৳11,000 / 30d, Pro ৳20,000 / 30d. Each has a product slider — decreasing products auto-adds messages at per-tier ratios (+10 / +25 / +20 / +10). Merchants never buy directly; admin attaches a plan to a page during page create/edit (like the Meta connection block). Merchants view current plan + available plans read-only. Three-state lifecycle ACTIVE → HALTED (msg=0) → GRACE (server expired, 15-day countdown) → hard delete; grace countdown always starts at `server_paid_until` regardless of when messages ran out. Cross-cutting non-negotiable: no LLM call without an active subscription (M16 gate at `integrations/openai_client.py` + arch_lint rule). Package definitions JSON-seeded from `backend/config/subscription_packages.json`. Infra deferred — currently on local PC via ngrok. Full spec in **Appendix F**. Implementation order: M6 (done) → M10 → M14 → M11 → M15 → M16 → M17 → M18, then S6-CLEANUP (C1–C4).

Previously shipped, not yet smoke-tested by user (unchanged):
- `feature/S6.M5-invoice-pdf`
- `docs/S6.M4-remove-payment-gateway`
- `feature/S7.M1-async-enrichment-queue`

Uncommitted repo state on resume: clean (backend + frontend both on `develop`).

### Next session — how to resume

**User side (before starting the next session):**
1. **Full DB reset required** — `fix/orders-move-to-page-panel` dropped `orders.reviewed_by_admin_id`. Standard `docker compose down -v && docker compose up -d` per the schema-change memory. Bootstrap will re-seed.
2. **S7.M5 requires an arq-worker restart** so it picks up the new `import_csv_rows_task` registered in `app/worker_settings.py`. The `down -v && up -d` from step 1 already covers this.
3. Frontend needs no restart beyond whatever normally serves it.

**Session-start phrase (any of these works):**
- `continue the plan`
- `start next milestone`
- `start S9.M4`

**What the assistant does automatically:**
- Reads this Currently-active line → next milestone is S9.M4 (cost-cap throttle — daily USD > threshold blocks non-critical LLM calls). Small.
- Loads that row from the section-9 roadmap.
- Cuts the matching `feature/*` branch off `develop` and starts.

**Standing follow-ups (not blockers, tracked from earlier merges):**
- S2.M3 `authedFetch` migration for legacy API call sites — pick up any time.
- S3.M2 real `is_active` column on Product (currently mapped through stock) — deferred.
- S4.M5 manual Meta App Review submission steps — need Meta account access.
- S5.M2 `changed_by_admin_id` threading on the SKU update endpoints — small follow-up.
- S7.M2 re-enrichment after a live-product merge — merging currently overlays fields but leaves embeddings / enriched_metadata untouched, so description / category changes can drift bot answers. Re-embed on merge when semantic fields change.
- **S6.C1 finish** — drop `ServerAccessTier` / `ProductPack` / `MessagePack` models + repos + `PageAccount.server_tier_id` + `sku_price_history_service` as the tail-end of S6.M10 (BundlePack assignment endpoint must move `purchase_service` off the legacy SKU tables first).
- **S6.C4 finish** — add the "current BundlePack summary" panel to `PageAccounts.jsx` once S6.M10 adds `PageAccount.bundle_pack_id` (or equivalent link).

### Completed milestones

| ID | Title | Merged | Branch |
|---|---|---|---|
| S0.M1 | core/ + shared/ split | 2026-08-15 | `refactor/S0.M1-core-shared-split` |
| S0.M2 | integrations/ folder + single OpenAI client | 2026-08-15 | `refactor/S0.M2-integrations-folder` |
| S0.M3 | modules/ skeleton — every file relocated into its bounded-context module (auth, admin, pages, catalog, customers, bot, billing); old routers/, repositories/, services/, services_admin/, utils/, convo_log.py, system_log.py deleted after end-to-end verification | 2026-08-16 | `refactor/S0.M3-modules-skeleton` |
| S0.M4 | Architecture lint + full compliance sweep — added `backend/scripts/arch_lint.py` (grep-based checks for the 4 module-boundary rules), pre-commit wiring, and runbook. Fixed every pre-existing violation in one pass: main.py extracted to wiring-only (webhook router / recent_messages / send_meta_message / schedulers / exception_handlers all moved into their owning modules); ~50 db.query calls relocated into new/extended repositories under modules/{customers,catalog,bot,pages}/repositories/; every cross-module read now goes through the target module's service (page_service, admin_service, product_service, cost_log_service, customer_service). Final state: `arch_lint: OK — 0 violations`. | 2026-08-16 | `refactor/S0.M4-arch-lint` |
| S2.M1 | Login rate limit (5/15 min per IP) — wired `@limiter.limit(LOGIN_RATE_LIMIT)` on admin_login + page_login via slowapi. Env-configurable via `LOGIN_RATE_LIMIT`. 6th attempt from the same IP returns 429 through the existing ApiErrorResponse-shaped handler. | 2026-08-16 | `feature/S2.M1-login-rate-limit` (+ `fix/S2.M1-missing-login-rate-limit-const`) |
| S2.M2 | **Design pivoted after ship (2026-08-16)** — was email-style forgot/reset flow, replaced with admin-triggered reset + all-session invalidation per user directive. See `fix/S2.M2-admin-triggered-reset` (backend + frontend). New surface: `POST /api/admin/pages/{id}/reset-password` returns a freshly-generated plaintext password once, rotates the page's `session_epoch` so every existing access + refresh token for that page becomes invalid on next request. Removed: email-based `/api/auth/page/forgot-password` / `/reset-password` endpoints, `password_reset_token_hash` + `password_reset_expires_at` columns, PageForgotPassword / PageResetPassword pages, "Forgot password?" link on page login. | 2026-08-16 | `feature/S2.M2-page-password-reset` (superseded by `fix/S2.M2-admin-triggered-reset`) |
| S2.M3 | JWT refresh / rotation — both login endpoints now return `{access_token, refresh_token, token_type}`. Refresh tokens 7 days (env `REFRESH_TOKEN_EXPIRE_DAYS`), carry `token_use="refresh"` + `jti`. New `POST /api/auth/refresh` verifies, adds the old jti to an in-memory revocation set, mints a fresh pair. Old refresh token cannot be reused → 401. **Trade-off**: revocation is in-process, single-worker only; wire to Redis before scaling out. Frontend: `refreshTokens()` + `authedFetch()` helpers added, login pages store both tokens, `clearAuthState()` clears both. Individual API call sites not yet migrated to `authedFetch` — follow-up. | 2026-08-16 | `feature/S2.M3-jwt-refresh` |
| S2.M4 | Admin activity log surfaced in UI — reads `logs/system.log` (JSONL) with filters (kind / actor / result / date range). Backend: `modules/admin/services/activity_log_service.py` scans up to 50k tail lines to bound memory, returns newest-first pages with `total`, `scanned_from_end`, `known_kinds`. `GET /api/admin/activity-log`. Frontend: `/admin/activity-log` page with filter form, table (Time / Kind / Result pill / Actor / Details JSON), 50-per-page pagination, "scanned recent window only" hint. Sidebar link under Message Pipeline. | 2026-08-16 | `feature/S2.M4-admin-activity-log` |
| S3.M1 | Bulk actions on Pages — `POST /api/admin/pages/bulk {action, page_ids}` with per-id success/failure reporting. Supported actions: `delete` (cascades business_profile), `enable_llm`, `disable_llm`. Plan's "activate/deactivate" mapped to LLM toggles since there's no separate page-active column; noted for future divergence. Frontend: header + per-row checkboxes on the admin Pages table, sticky bulk-action bar with Enable/Disable/Delete + Clear, feedback banner shows "{X} succeeded, {Y} failed". | 2026-08-16 | `feature/S3.M1-admin-bulk-page-actions` |
| S3.M2 | Bulk actions on Products — `POST /api/admin/products/bulk {action, product_ids}` mirroring the pages endpoint shape. Actions: `delete` (also cleans linked ProductUpload), `activate` (stock=1), `deactivate` (stock=0). Plan's activate/deactivate mapped through stock since there's no is_active column on the Product model; deferred to a later Admin milestone if a real hide-vs-delete distinction is needed. Frontend: replaced the existing stub bulk-delete handler in AdminProductsList with real API calls; added Activate / Deactivate buttons to the existing bulk bar. | 2026-08-16 | `feature/S3.M2-admin-bulk-product-actions` |
| S3.M4 | Admin `/llm/stats` endpoint — `GET /api/admin/llm/stats` returns aggregate cache stats for both IntentCache (exact + embedding match) and UnrecognizedQuery: row count, cumulative hit_count, avg hits/entry, most recent activity. Single aggregation query per table (no N+1). Cross-module wiring goes admin_service → bot_intent.get_cache_stats → intent_cache_repo.stats (rule 2 clean). No dead `/admin/local-llm/*` routes needed removal — that family was retired with the "no local LLM" shift in S0. Frontend page ships in S3.M5. | 2026-08-16 | `feature/S3.M4-llm-stats-endpoint` |
| S3.M5 | LLM stats frontend — new `/admin/llm-stats` page. Two sections (IntentCache + UnrecognizedQuery) each showing Entries / Cumulative hits / Avg hits per entry / Last activity stat cards. Auto-refresh every 30 s via react-query refetchInterval + manual Refresh button. Sidebar link "LLM Stats" added after Customers. | 2026-08-16 | `feature/S3.M5-llm-stats-frontend` |
| S3.M6 | Page-owner onboarding tour + TTFV metric. **Design deviation from plan**: no Shepherd.js / Intro.js dependency; built a minimal 4-step React banner component (`OnboardingTour.jsx`) with localStorage-persisted step + dismiss state. Rendered on page-owner Dashboard. TTFV computed from existing timestamps (page.created_at → earliest product.created_at), no schema change: `GET /api/admin/metrics/ttfv` returns median/mean + activation rate + per-page breakdown. Admin `/admin/ttfv` page shows 6 stat cards + per-page table. Sidebar link "TTFV Metric" after LLM Stats. Auto-refresh 60 s. | 2026-08-16 | `feature/S3.M6-onboarding-tour` |
| S3.M7 | Empty-state UX. Added reusable `src/components/EmptyState.jsx` (icon + title + body + optional action link/button). Refactored the admin product-review empty state to the new pattern ("📥 Nothing to review — All caught up. New submissions from page owners will appear here for approval."). Existing empty states in Pages / PageProducts / PageAccounts that already had actionable copy ("Click Register Page…" etc.) were left unchanged to avoid churn. Orders list not surfaced as a frontend page today, so no empty state added there. | 2026-08-16 | `feature/S3.M7-empty-states` |
| S4.M1 | Reconnect Meta flow (expired access token) — frontend-only. Admin can re-run the connect flow on an already-connected page to replace stored credentials. Row kebab menu adds a "Reconnect Meta" action for is_meta_connected pages; ConnectMetaModal swaps its title / subtitle / submit label based on `page.is_meta_connected`. Backend endpoint is idempotent (already re-runs verify + re-subscribes webhook), so no server change needed. | 2026-08-16 | `feature/S4.M1-meta-reconnect` |
| S4.M2 | Webhook subscription health-check — `GET /api/admin/pages/{id}/webhook-health` calls Meta's `/{page_id}/subscribed_apps` and returns status ∈ {healthy, missing_messages_field, not_subscribed, not_connected, error} + the raw subscribed_fields list. Frontend: "Check Webhook Health" kebab action on Meta-connected pages, alert-based status readout (diagnostic-only, doesn't need a full modal). | 2026-08-16 | `feature/S4.M2-webhook-health-check` |
| S4.M3 | Meta webhook signature enforcement — bad or missing `X-Hub-Signature-256` → 401 (was 403 through the generic error handler). SignatureValidationError now caught separately in the router. DEV_MODE=1 with an empty META_APP_SECRET bypasses the check (warning logged) so local admins can hit the endpoint without a real app secret; prod always has META_APP_SECRET set, so the bypass condition can't fire there. | 2026-08-16 | `feature/S4.M3-webhook-signature` |
| S4.M4 | Meta 24-hour messaging window enforcement — `POST /api/page/messages` blocks freeform sends when the customer hasn't messaged the page in the last 24 h. Uses `ConversationSession.last_message_at` (already updated on every inbound message, never on outbound), no schema change. Message-tag sender relaxation lands with S4.M7. | 2026-08-16 | `feature/S4.M4-meta-24h-window` |
| S4.M5 | Meta App Review submission prep — **partial-shipped**. Audit doc `docs/reports/meta-compliance-20260816.md` cross-references every Meta rule against the enforcing code (webhook signature / 24-h window / audit logs / credential handling) and lists the remaining gap items needed for a real submission (data-deletion + deauthorize callback endpoints, public privacy + TOS URLs, screencasts, business verification, actual submission filing). The manual steps need Meta account access and public URLs, so this milestone stays open with sign-off pending in section 5 of the doc. | 2026-08-16 | `feature/S4.M5-meta-app-review` |
| S4.M7 | Meta message-tag classifier for outside-24h sends. `SendMessage.message_tag` optional; valid values: `CONFIRMED_EVENT_UPDATE`, `POST_PURCHASE_UPDATE`, `ACCOUNT_UPDATE` (constant `VALID_MESSAGE_TAGS` in `integrations/meta_graph`). Outside 24 h + no tag → 400. Outside 24 h + valid tag → allowed; `send_text_from_page` switches to `messaging_type=MESSAGE_TAG`. Inside 24 h + tag → tag ignored (avoid double-billing against tag quota). Opt-out check (S4.M6) still runs first. | 2026-08-16 | `feature/S4.M7-message-tag-classifier` |
| S5.M1 | Auto-seed 12 reference SKU rows on fresh install. `bootstrap._seed_sku_rows()` inserts 4 ServerAccessTier (Basic / Growth / Pro / Enterprise), 4 ProductPack (50 / 200 / 1k / 5k), 4 MessagePack (Starter 5k / Growth 20k / Pro 100k / Enterprise 500k). Idempotent — inserts only when `code` doesn't already exist; admin edits after boot are preserved on restart. Prices are placeholder BDT-cents; admin edits via existing SKU UIs. | 2026-08-16 | `feature/S5.M1-sku-autoseed` |
| S5.M2 | Historical SKU price change log. New `sku_price_history` table (requires DB reset) with sku_type / sku_id / sku_code / old_price_cents / new_price_cents / changed_by_admin_id / changed_at. Write path hooked into each SKU update service (server_tier / product_pack / message_pack) — inserts only when price_cents actually changed. Read: `GET /api/admin/skus/price-history?sku_type=&sku_id=&offset=&limit=` (newest-first, delta_cents precomputed). Rule 2 clean via new `sku_price_history_service.list_history` pass-through. Router-side `changed_by_admin_id` threading is a follow-up (records with None until then). | 2026-08-16 | `feature/S5.M2-sku-price-history` |
| S5.M3 | Admin SKU UI: sort + active filter. Applied inside the shared `CatalogPage.jsx` so all three SKU pages (ServerAccessTiers / ProductPacks / MessagePacks) get the improvement at once. New "Only active" checkbox + sort dropdown (Newest / Oldest / Price ↑ / Price ↓ / Name A→Z / Name Z→A) applied client-side over the current paginated slice. | 2026-08-16 | `feature/S5.M3-sku-admin-ux` |
| S6.M1 | Daily cron for server_status transitions (`active → grace → lapsed`). New `page_account_service.sweep_server_statuses(db)` iterates every PageAccount via a new `page_account_repo.list_all()`, calls the existing `refresh_status()` per row, commits once, and returns `{scanned, transitions, final_counts}`. New `modules/billing/services/schedulers.py` runs the sweep on a 24 h asyncio loop (same pattern as bot schedulers); wired from main.py startup. Manual trigger: `POST /api/admin/pages/server-status/sweep` (admin-only) invokes the same code path and returns the summary — used for the plan's "test with fixed dates → transitions correct" check. `system_log` records `server_status_sweep` events with `trigger=scheduler\|admin`. arch_lint rule 4 allowlist generalised from bot-only to any `modules.*.services.schedulers` (kept narrow — must literally be a `schedulers` module). | 2026-08-16 | `feature/S6.M1-server-status-cron` |
| S7.M1 | Async enrichment queue via ARQ. Added `redis` + `arq-worker` services to docker-compose (redis 7-alpine with an AOF volume; arq-worker reuses the backend image via `command: arq app.worker_settings.WorkerSettings`). New deps `arq` + `redis` in requirements.txt; new `REDIS_URL` in settings.py. Filled the S9.M2-placeholder `integrations/arq_queue.py` with a lazy `get_arq_pool()` + shutdown hook wired into main.py. New `modules/catalog/services/enrichment_worker.py` holds `enrich_upload_task` + `enrich_bulk_task` — thin coroutines that open a DB session, mark JobTracker processing, run the existing `batch_enrichment_orchestrator`, and mark completed/failed. New `app/worker_settings.py` registers both tasks (max_jobs=4 matching orchestrator concurrency; job_timeout=30 min; max_tries=3 for retry-on-crash). `admin_product_upload.py` rewritten: approve + bulk-approve endpoints are now `async def` that enqueue via ARQ; killed `_approve_background`, `_bulk_approve_background`, and the `asyncio.new_event_loop()` sync-context shim. SSE endpoints in `job_tracking.py` untouched — they still poll JobTracker with `db.expire_all()`, so worker-container commits surface via the same stream. Frontend contract identical (`{job_id}` / `{job_id, approved_count}`); no code change needed. Rule 4 stays clean because `worker_settings.py` lives at app root but is only imported by the arq CLI, never by main.py. | 2026-08-16 | `feature/S7.M1-async-enrichment-queue` |
| S6.M5 | Invoice PDF generation. New pure-Python `reportlab` dep (no system libs needed for Docker). `modules/billing/services/invoice_service.py` renders an A4 invoice per Purchase — header with issuer + invoice number (first 8 chars of purchase id), page name as bill-to, single line-item showing SKU display_name + code + grant summary (server days / product slots / messages), total, and payment block (method / ref / note). Falls back gracefully when the SKU row was deleted post-purchase. Admin endpoint `GET /api/admin/pages/{page_id}/purchases/{purchase_id}/invoice.pdf` serves the PDF via `Response(media_type="application/pdf")`. New page-owner router `modules/billing/routers/page_purchases.py` exposes `GET /api/page/purchases` (own list) and `GET /api/page/purchases/{id}/invoice.pdf` (own download only — invoice service filters by page_id so cross-tenant IDs 404). New `purchase_repo.get_for_page(db, page_id, purchase_id)` keeps rule 1 clean. Frontend: `_downloadInvoicePdf()` helper in api.js triggers a browser save-as using the Content-Disposition filename; wired into admin PageAccounts Recent Purchases table ("Download PDF" per row) and page-owner TopUpRequests table (approved requests only, uses `created_purchase_id`). S6.M4 (bKash / SSLCommerz sandbox) was **removed** on the same day to lock payment as manual-only for the project lifetime — page owner pays admin out-of-band, admin approves via S6.M3 or records purchase directly. | 2026-08-16 | backend `feature/S6.M5-invoice-pdf` + matching frontend branch |
| S8.C4 | Cancelled S8.M4 (per-PSID rate limit) — roadmap-only, no code. Row removed from section 9. | 2026-08-17 | (doc-only, folded into `feature/S8.C1-remove-opt-in-tracking`) |
| S8.C1 | Removed opt-in / opt-out tracking. Dropped `customer_profiles.opted_in` + `opted_out_at` columns; removed `POST /api/page/customers/{psid}/opt-out` + `/opt-in` endpoints, `customer_service.is_opted_in` + `set_opt_status`, `customer_profile_repo.set_opt_status`, and the send-side gate in `POST /api/page/messages`. Send now only checks the S4.M4 24-h window + S4.M7 message-tag rules. **Requires DB reset**. | 2026-08-17 | `feature/S8.C1-remove-opt-in-tracking` |
| S8.C5 | Removed admin customers search. Deleted `GET /api/admin/customers/search`, `customer_service.search_customers_across_pages`, `customer_profile_repo.search_across_pages`, and frontend `/admin/customers` route + `AdminCustomerSearch.jsx` page + sidebar link. Admin support workflow shifts to searching orders by phone / transaction id (S8.M11 filters). | 2026-08-17 | `feature/S8.C5-remove-admin-customer-search` (backend + frontend) |
| S8.M12 | Approve / reject → end-customer Meta notification. Approve sends Bangla confirmation with delivery ETA (from `business_profile.max_delivery_days`, fallback "কয়েক দিন") + confirmed delivery address (from `Order.customer_address`). Reject sends the admin's note as the rejection reason ("দুঃখিত…কারণ: …"). Both routes go through `_notify_customer` which checks the S4.M4 24-h window (via new `intent.meta_window_remaining_seconds`) — if closed, send is skipped and response returns `notified=false` so the admin UI can flag "customer will not receive automated notification". Send failure never rolls back the approve / reject DB change. | 2026-08-17 | folded into `feature/S8.M11-admin-order-approval-ui` |
| S8.M11 | Approve / reject pending-order queue + Meta-window countdown. New `orders.payer_phone` + `payment_method` + `admin_note` + `reviewed_at` columns (**requires DB reset**). Repo: `orders_repo.list_awaiting_review(page_id, offset, limit) → (rows, total)` + `get_order_by_id`. Service: `modules/customers/services/order_review.py` — pure pass-through for rule 2, page-scoped (`approve_for_page`, `reject_for_page`, `list_awaiting_review_for_page`) so an order on a different page 404s. **Originally shipped as an admin surface**; moved wholesale to the page-owner panel on 2026-08-17 by `fix/orders-move-to-page-panel` — see that row below. Live endpoints: `GET /api/page/orders/pending` (each item enriched with `messaging_window_remaining_seconds` from `intent.meta_window_remaining_seconds`) + `POST /api/page/orders/{id}/approve` + `POST /api/page/orders/{id}/reject` (mandatory `admin_note`, min 5 chars). Frontend `/page/pending-orders` with per-row Reject modal + Approve, Meta-window pill (green → amber < 2h → red < 30min → "closed" struck-through past 24h) — Approve disabled when window closed. Auto-refresh every 30 s; countdown re-renders every 1 min. Sidebar link "Pending Orders" in the page-owner Manage group. arch_lint clean. | 2026-08-17 | `feature/S8.M11-admin-order-approval-ui` → relocated by `fix/orders-move-to-page-panel` |
| Fix | Move S8.M11 pending-order review from admin panel to page-owner panel. Deleted `modules/admin/routers/admin_orders.py`; three new endpoints (`GET /pending`, `POST /{id}/approve`, `POST /{id}/reject`) added to the existing page-owner router with `Depends(auth.get_current_page)` and page-scoping in the service layer. Dropped the `Order.reviewed_by_admin_id` FK (redundant — `page_id` on the row identifies who acted). Frontend renamed `AdminPendingOrders.jsx` → `PagePendingOrders.jsx`, repointed API helpers to `_pageAuthHeaders`, moved sidebar link from admin Content group into page-owner Manage group. **Requires DB reset** for the column drop. arch_lint clean. | 2026-08-17 | `fix/orders-move-to-page-panel` (backend + frontend) |
| S8.M1 | Idempotent order creation. Added `UniqueConstraint("page_id", "psid", "transaction_id", name="uq_orders_page_psid_txn")` on the Order model (**requires DB reset**). Nullable `transaction_id` rows (draft path) are exempt by Postgres NULL semantics, so the constraint only guards the S8.M10 form path. New `orders_repo.find_by_txn` + `orders.find_by_txn` pass-through (rule-2 clean cross-module hook). `messenger.py` pre-checks `find_by_txn` before insert; on hit, acks the customer with "we already have this order" instead of racing the DB. `IntegrityError` on concurrent inserts is caught as a safety belt with the same ack. arch_lint clean. | 2026-08-17 | `feature/S8.M1-idempotent-order-create` |
| S9.M1 | Webhook deduplication (Redis SET NX EX, 24 h TTL, keyed on Meta `message.mid`). New `app/integrations/redis_dedup.py::claim_mid` reuses the S7.M1 arq-side pool (no new Redis connection) — `SET webhook:mid:<mid> "1" NX EX 86400` returns True on first sighting, False on duplicate. `webhook.py` gates `background_tasks.add_task(process_messaging_event, …)` + `recent_messages.add` behind the claim; duplicates increment `dropped_duplicates` in the 200 response body for observability. Signature validation + `process_webhook_payload` audit-log path stay outside the gate so redelivery attempts still leave a paper trail. Rule 3 clean (`redis_dedup` imports arq via `arq_queue`, not `redis`/`arq` directly). No schema change. | 2026-08-17 | `feature/S9.M1-webhook-dedup` |
| S9.M2 | ARQ queue in front of webhook. `POST /webhook` no longer runs the messenger pipeline in FastAPI BackgroundTasks — new `modules/bot/services/webhook_worker.py::process_webhook_event_task` is enqueued via `pool.enqueue_job(...)` and executed in the arq-worker container. Registered in `WorkerSettings.functions` alongside the existing enrichment / CSV tasks. Reuses `process_messaging_event` unchanged (it already opens its own SessionLocal). Webhook handler drops the unused `background_tasks` FastAPI dependency; response body gains `enqueued: N` counter. Dedup gate (S9.M1) runs BEFORE the enqueue so Meta redeliveries don't fan out to the worker. `/webhook/test-message` (dev-only) still uses BackgroundTasks; scheduled removal in `chore/S9-remove-inline-webhook-processing` once the queue path is smoke-tested. arch_lint clean. **Requires arq-worker restart** to pick up the new task registration. | 2026-08-17 | `feature/S9.M2-webhook-arq-queue` |
| S9.M3 | OpenAI circuit breaker. New `core/circuit_breaker.py` (generic `CircuitBreaker` + `CircuitOpenError`, thread-safe, half-open on cool-down elapse, `snapshot()` for future admin observability). New `integrations/openai_client.py::openai_breaker` singleton (`failure_threshold=3`, `open_seconds=60`) + `call_openai(fn)` wrapper + `get_client_with_timeout(2.0)` helper matching the plan's ">2 s timeout" rule. `intent.classify_intent` LLM call now routes through `call_openai`; on `CircuitOpenError` returns a new `intent="system_backoff"` (`source="circuit_open"`). `messenger.py` gets a new short-circuit branch that serves the Bangla "একটু ব্যস্ত আছি, দুঃখিত!" deterministic reply and skips downstream LLM calls entirely — no session mutation, no search cascade, no risk of a second breaker trip on the same message. Other OpenAI call sites (enrichment / embedding / adaptive-search) still use the raw client; migrate on demand. arch_lint clean. No schema change; no worker restart (per-process in-memory state). | 2026-08-17 | `feature/S9.M3-openai-circuit-breaker` |
| S8.M10 | Payment-form reply parser → auto-create self-contained Order. Extended `orders.try_parse_order_form` to recognise `Payer Phone:` (ordered before `Phone:` so it doesn't get swallowed) + exposes `REQUIRED_FORM_FIELDS`. Messenger runs the parser BEFORE any intent classification: (a) if the message carries any form-shaped signal (txn / payer_phone / address) but is missing required fields, bot resends the template with the missing labels called out; (b) if all five fields are present, materialises a self-describing Order (`page_id`, `psid`, `customer_name`, `customer_phone`, `customer_address`, `transaction_id`, `total_price` = delivery_charge, `delivery_zone` from `orders.determine_delivery_zone`, `status="awaiting_admin_review"`) — no CustomerProfile lookup, no cart, one order per form. Delivery charge follows area overrides then `delivery_charge_default`. Payer_phone captured in the system log for audit; dedicated Order columns for payment metadata land alongside S8.M11's admin UI. Idempotency (unique psid+page+txn) is S8.M1's job. Ack reply: "ধন্যবাদ! আপনার অর্ডার তথ্য পেয়েছি — টিম যাচাই করবে". arch_lint clean. | 2026-08-17 | `feature/S8.M10-payment-form-parser` |
| S8.M9 | COD delivery-charge-first payment prompt. When a customer's message classifies as `order_intent` / `cart_modify` / `checkout_intent` on a page with `business_profile.cod_enabled=true` + at least one entry in `accepted_payment_methods`, the bot replies in Bangla with (a) each stored payment method + number ("• Bkash: 017…"), (b) the delivery charge as an advance-payment note (from `delivery_charge_default`), and (c) a strict 5-line form template the customer must copy + fill: `Name / Phone / Address / Payer Phone / Transaction ID`. When COD is off or no payment methods configured, falls back to a polite "contact the page directly" note. S8.M10's parser will consume the reply and create the Order. No schema change; no doc rebuild. arch_lint clean. | 2026-08-17 | `feature/S8.M9-cod-payment-prompt` |
| S8.C6 | Dropped CustomerProfile + Cart + CartItem tables entirely. Order is now fully self-describing: `page_id`, `psid`, `customer_name`, `customer_phone`, `customer_address` snapshotted directly on the row (no FK to any customer table). Deleted files: `customer_service.py`, `customer_profile_repo.py`, `cart_repo.py`. Rewrote `orders_repo.py` + `orders.py` to key on `(page_id, psid)` and dropped Cart helpers (`list_cart_items`, `resolve_cart_item`). `page_operator_repo.py`: removed `list_profiles_for_page`, `find_profile_for_page`, `count_orders_for_profile`, `find_cart_for_profile`, `list_cart_items`, `delete_cart_items`; order queries return `list[Order]` not `list[tuple[Order, CustomerProfile]]`. `page.py` router: deleted `/api/page/customer-profiles` and `/api/page/cart/{profile_id}` endpoints; `_serialize_order` reads directly from Order columns. `schemas.py` `OrderResponse` no longer carries `customer_profile_id` (replaced with `page_id` + `psid`). `messenger.py`: deleted the eager CustomerProfile create block, the checkout-lock guard, the `_handle_checkout_flow` function, `_get_active_draft_order`, and the `order_intent` / `cart_modify` / `checkout_intent` branches — customers hitting those intents now get a Bangla "ordering system is being upgraded" stub until S8.M9-M12 lands the single-shot COD form. `schedulers.py` + `intent.py`: dropped `cleanup_expired_carts` + its hourly loop. arch_lint clean; every touched Python file parses. **Requires DB reset** (drops `customer_profiles`, `carts`, `cart_items`, adds `orders.page_id / psid / customer_name / customer_phone / customer_address`, removes `orders.customer_profile_id`). | 2026-08-17 | `feature/S8.C6-drop-customer-profile` |
| S8.C3 | Removed language lock-in. Dropped `conversation_sessions.preferred_language` column and the `switch_to_english` write path in `intent.get_or_update_session`. `get_preferred_language` kept as a shim returning `None` (= default Bangla) so untouched call sites in `messenger.py` still work — every `_t(lang, BN, EN)` falls through to BN, which matches the section-1 "Bangla-only replies" non-negotiable that made the lock-in moot in the first place. **Requires DB reset**. | 2026-08-17 | `feature/S8.C3-remove-language-lockin` |
| S8.C2 | Removed trust score + `bot_enabled` per-customer mute. Dropped `customer_profiles.trust_score` + `bot_enabled` columns; removed `TRUST_AUTO_DISABLE_THRESHOLD`, the trust-penalty decrement on checkout cancel + spam-order paths, and the webhook silent-mute short-circuit (every inbound message is now processed — global slowapi rate limits stay). Deleted `POST /api/page/orders/{id}/block` (its only job was flipping `bot_enabled`) and `POST /api/page/customer-profiles/{id}/reset`. Spam-order still marks the row rejected and opens a fresh draft; there's no per-customer mute list to protect against repeat offenders. `OrderResponse.trust_score` field removed. **Requires DB reset**. | 2026-08-17 | `feature/S8.C2-remove-trust-score` |
| S6.C2 | Removed the merchant top-up request surface entirely. Deleted `TopUpRequest` model + Pydantic schemas + `top_up_request_repo` + `top_up_request_service` + `admin_top_up_request` + `page_top_up_request` routers + main.py wiring. `/openapi.json` shows zero top-up paths after this branch. Merchants now request plan changes via home page form / WhatsApp; admin assigns via S6.M10 when it lands. **Requires DB reset** (drops `top_up_requests`). | 2026-08-18 | `chore/S6-legacy-catalogs-teardown` (backend) |
| S6.C1 | **Partial** — legacy 3-SKU teardown, admin surface + seeds only. Deleted `admin_server_tier` / `admin_product_pack` / `admin_message_pack` routers + `page_catalog` router + `server_tier_service` / `product_pack_service` / `message_pack_service` + `bootstrap/legacy_skus.py` (and its wiring). **Kept intentionally** (drops with S6.M10): `server_tier_repo` / `product_pack_repo` / `message_pack_repo`, the 3 model classes, `PageAccount.server_tier_id` FK, `sku_price_history_service` — all still consumed by `purchase_service` until BundlePack assignment lands. Plan's C1 test ("fresh install boots without the 3 old tables") therefore **not yet met**; follow-up chore branch after M10. | 2026-08-18 | `chore/S6-legacy-catalogs-teardown` (backend) |
| S6.C4 | **Partial** — legacy frontend teardown. Deleted `ServerAccessTiers.jsx` / `ProductPacks.jsx` / `MessagePacks.jsx` / `AdminTopUpRequests.jsx` / `PageTopUpRequests.jsx`; removed matching `App.jsx` routes; removed sidebar entries ("Product Packs", "Top-up Requests", "Request Top-up"); stripped every legacy client from `src/api.js` (`serverTierApi` / `productPackApi` / `messagePackApi` / `fetchPageServerTiers|ProductPacks|MessagePacks` / the 5 top-up helpers / unused `recordPurchase`). Rewrote `PageAccounts.jsx`: dropped the SKU-typed `PurchaseModal` + "Record Purchase" button + 3 SKU-list queries. **Not shipped**: the plan's "show current BundlePack summary" panel — needs `PageAccount.bundle_pack_id` which S6.M10 will add. `vite build` green. | 2026-08-18 | `chore/S6-legacy-catalogs-teardown` (frontend) |
| S7.M5 | CSV bulk enrichment via async queue. New `csv_import_worker.import_csv_rows_task` (registered in `app/worker_settings.py` next to the enrichment tasks) walks each pre-parsed row inside the arq-worker container, validates + creates the draft ProductUpload, and updates the JobTracker slot for that row. Router `POST /api/page/uploads/csv` now parses the file into a list of dicts (fast), seeds the JobTracker with synthetic `csv-row-N` slot ids so the shared SSE stream shows per-row status, enqueues via `get_arq_pool()`, and returns `{job_id, total_rows, parse_errors}` immediately. Frontend `ProductManagement.jsx` swaps the old sync response handling for a SSE subscription (via `streamPageJobProgress`) and renders a per-row progress bar next to the CSV upload widget. Reuses S7.M1 arq-worker container — worker needs a restart to pick up the new task registration. CSV → LIVE still requires submit-for-review + admin approval (S7.M1 enrichment queue). | 2026-08-17 | backend `feature/S7.M5-csv-async-enrichment` + matching frontend branch |
| S7.M4 | Cost pre-estimate + merchant confirm (Gate G4). Backend adds `product_upload_service.estimate_upload_cost(db, page_id, upload_ids)` — walks each id through the existing tiktoken-backed `estimate_product_tokens`, filters by page ownership + submittable status (draft \| rejected), and returns `{items, skipped[{upload_id, reason}], counts, total_estimated_tokens, total_estimated_cost_usd, total_estimated_cost_bdt}`. New endpoint `POST /api/page/uploads/estimate-cost` wraps it. Frontend routes every submit path (per-row Submit, sticky "Submit N selected" bar, "Send All Valid Products") through a Gate-G4 cost-preview modal that renders three stat cards (eligible / est. tokens / est. cost BDT + USD), a per-item breakdown table, and a warning strip for skipped items; only performs the actual submission on confirm. No schema change. arch_lint clean. | 2026-08-17 | backend `feature/S7.M4-upload-cost-preview` + matching frontend branch |
| S7.M3 | Batch resubmission for rejected products. Backend needed no change — `POST /api/page/uploads/bulk-submit` already accepts uploads in `draft` OR `rejected` status. The gap was UX: no way to filter to just rejected items and no per-row selection. Frontend `ProductManagement.jsx` adds (1) status filter chips (All / Draft / Rejected / Submitted / Under review / Processing / Not published) with live counts driven off the uploads list, (2) per-row checkboxes on submittable rows (`valid` + status ∈ {draft, rejected}) with a "Select all N submittable in this view" header, and (3) a sticky selection bar that appears when any row is picked — offers "Submit N selected" (posts to the same bulk-submit job so the existing SSE progress + auto-refetch reuse) and Clear. Existing "Send All Valid Products" button left alone as a broader shortcut. Frontend-only; no schema change. | 2026-08-17 | frontend `feature/S7.M3-batch-resubmit` |
| S7.M2 | Duplicate product detection (merge dialog). No schema change. Backend adds `product_repo.get_by_name_for_page` (case-insensitive) + `product_upload_repo.get_active_by_name_for_page` (case-insensitive, ignores soft-deleted) + `product_service.find_duplicate_for_page` (live-product first, active upload second) + `product_service.merge_upload_data_into_product` (overlays non-null category / description / price / discount_price / stock / post_link onto an existing Product; product_name preserved; bumps `version`). New endpoints: `GET /api/page/uploads/check-duplicate?name=…&exclude_upload_id=…` returns `{duplicate: null \| {match_type, id, product_name, category, description, price, discount_price, stock, post_link, submission_status?}}` and `POST /api/page/products/{product_id}/merge` (body = `ProductUploadCreate`). Frontend `ProductManagement.jsx` intercepts create/update-draft submit → calls check-duplicate first; on hit, opens a modal offering Merge (live product) / Edit existing draft (draft \| rejected) / Create as new anyway / Cancel. arch_lint clean. **Known limitation**: merging into a live product does NOT re-run enrichment, so embeddings can go stale when description / category change — tracked as a follow-up. | 2026-08-17 | `feature/S7.M2-duplicate-detection` (backend + frontend) |
| S6.M3 | Merchant-facing top-up request flow. New `top_up_requests` table (requires DB reset) with page_id / sku_type / sku_ref_id / amount_paid_cents / payment_method / payment_ref / payment_note / status (pending|approved|rejected|cancelled) / admin_note / reviewed_by_admin_id / reviewed_at / created_purchase_id. Page-owner endpoints (`POST /api/page/topup-requests`, `GET .../my-topup-requests`, `POST .../cancel`) + admin endpoints (`GET /api/admin/topup-requests` with status/page_id filters, `POST .../{id}/approve`, `POST .../{id}/reject`). Approve runs `purchase_service.record_purchase()` with the stored payload and threads the created `Purchase.id` back onto the request. Admin routers auth-gated via `get_current_admin`; page routers via `get_current_page`. New read-only page-owner catalog surface (`GET /api/page/catalog/server-access-tiers | product-packs | message-packs`) so the merchant UI can render SKU options for the request form (was previously admin-only). Frontend: `/page/topup` page for merchants (SKU-type chips + option dropdown + amount / method / ref / note + request list with cancel action) and `/admin/topup-requests` for admins (status + page filters + approve/reject modal with details preview + admin_note textarea). Sidebar links added under Manage (page owner) and Operations (admin). `system_log` records topup_request_created/cancelled/approved/rejected events. | 2026-08-16 | backend `feature/S6.M3-merchant-topup-request` + matching frontend branch |

### Completed docs / chore

| Date | Branch | Purpose |
|---|---|---|
| 2026-08-15 | `docs/S0-add-architecture-plan` | Added S0 + modular monolith spine to this plan |
| 2026-08-15 | `chore/remove-superseded-blueprint` | Removed superseded `project-blueprint.md` |
| 2026-08-15 | `docs/S0-progress-ledger` | Added this progress-ledger section |

### Bug fixes discovered along the way

| Date | Branch | Fix |
|---|---|---|
| 2026-08-15 | `fix/messenger-missing-re-import` | `messenger.py` was missing `import re` (pre-existing latent bug, surfaced when a webhook exercised the code path) |
| 2026-08-15 | `fix/page-me-shared-query` | Page-owner dashboard: Meta-connected banner flashed on refresh; rapid Ctrl+Shift+R triggered spurious logout on any non-401 response. Fixed by shared `usePageMe()` query hook + guard now redirects only on `UNAUTHORIZED`. Cleaned up duplicate `checkMetaConnection()` and dead `hooks/usePageAuthGuard.js` file. |
| 2026-08-15 | `fix/approval-progress-concurrent-jobs` | Admin product-review: approving product 2 while product 1 was still processing overwrote product 1's job in state (single-job-per-page context). Fixed by storing `Job[]` per page + aggregate progress bar summing across in-flight jobs. Scales to N concurrent approvals. |
| 2026-08-16 | `fix/approval-progress-duplicate-tick` (frontend) | ApprovalProgressBar per-item list rendered the status emoji twice because item.message from the SSE payload already carries a leading ✅/❌/⏳/⚠️/⬜; strip it in the component so only the component-controlled icon shows. |
| 2026-08-16 | `fix/cost-bdt-precision` (frontend) | Admin product-review Cost BDT column used .toFixed(1); tiny gpt-4o-mini per-row costs (~৳0.013) rounded to ৳0.0. Moved to .toFixed(4) to match USD column precision. |
| 2026-08-16 | `fix/approve-all-during-processing` (frontend) | Admin product-review Approve All button was disabled whenever any approval job was in-flight for the selected page — inconsistent with the row-level Approve button (already concurrency-safe per the Aug-15 concurrent-jobs fix). Dropped `hasActiveJob` from the disabled condition; backend pending-list + approve endpoints already exclude in-flight uploads, so no server-side change needed. Neighbouring notice reworded from "approval locked" to "new approvals will queue alongside it". |
| 2026-08-16 | `fix/S1.M1-admin-profile-page` (frontend) | S1.M1 verification surfaced that `GET /api/admin/me` had no frontend counterpart. Added `/admin/profile` route with a read-only profile view (avatar + name + email + admin id + role) following the tailadmin `profile.html` template pattern. Wired "My Profile" link into the existing header user dropdown, guarded by `isAdmin` so page owners don't see the admin-only link. Backend already had the endpoint; frontend-only. |
| 2026-08-16 | `fix/approve-list-stale-after-single-approve` (frontend) | Approving a single product via the details modal left the row in the pending table for 3 s (delayed refetch), and a second click on that row hit the backend guard with "Cannot approve product in 'approved' status". Fix: optimistic-drop the row from the react-query cache immediately on approve / bulk-approve / reject success; also translate the internal-state 400 message into actionable copy per status (approved / rejected / live / enriching) via `friendlyActionError()`. |
| 2026-08-17 | `fix/admin-reset-password-modal` (frontend) | Admin Pages row's "Reset Password" action used a native browser `confirm()` — inconsistent with the styled `DeleteModal` used for the same row's Delete. Added `ResetPasswordConfirmModal` (mirrors DeleteModal shape with an amber warning icon, cancel + primary buttons, inline error rendering) and rewired `triggerReset` → `performReset` so success still hands off to the existing new-password display modal. |

### Upcoming (immediate horizon)

| Order | Milestone | Notes |
|---|---|---|
| 1 | S1.M1 – S1.M7 | verification pass on existing state (after S0.M4 lands) |
| 2 | First real feature work — pick from S11.M3 / S11.M4 / S11.M5 dead-code removals OR S14.M7 HTTPS per Appendix E Month 1 | |

---

## 1. Non-negotiables

- **AWS only.** One EC2 (FastAPI + Postgres + Redis) → RDS at ~100 merchants → ElastiCache at ~1,000.
- **LLM strategy — OpenAI is the only LLM in this system.**
  - `gpt-4o-mini` = classifier + small-talk / greeting / off_topic reply generator.
  - `text-embedding-3-small` (1536 dims) = every embedding.
  - `gpt-4o` = complex business_info + structured order-intent extraction.
  - `IntentCache` (exact + embedding) caches every classify. The cheapest call is one we never make.
  - Circuit breaker on OpenAI: > 2s timeout or 3 consecutive errors → 60s open → cached deterministic reply in the customer's language. No local fallback exists.
- **PostgreSQL is the single source of truth.** Redis and in-process caches are derivable.
- **All LLM cost logged** to `cost_logs` (USD + BDT).
- **Embeddings ship from day one.** No "without embeddings" build.
- **English catalogs.** Customers can message in Bangla / English / Banglish — enrichment translates the catalog side.
- **Bangla-only replies.** The bot always answers in Bangla, regardless of the customer's query language. English proper nouns (product names, brand names, page name, category strings, phone / URL / transaction ID) are preserved verbatim inside the Bangla reply. See section 12 for the mechanism (per-page LLM-generated `page_reply_templates`).
- **No LLM-freeform reply generation at reply time.** All replies to greeting / small_talk / off_topic / abuse / not_found / catalog_overview come from `page_reply_templates`, LLM-generated once at page setup (section 12). The LLM at reply time only classifies + verifies + normalises; it never writes the customer-facing text.
- **Text only.** No image search, no voice v1 (voice is a moat milestone in section 10).
- **Full DB reset on every schema change** (`docker compose down -v && docker compose up -d`). No `ALTER TABLE`, no Alembic. Bootstrap rebuilds everything.
- **Docker is the user's territory.** The assistant reads (`docker ps`, `docker logs`, `curl`) but never runs `up/down/restart/build`.
- **Git-flow is mandatory** on every change (see section 8). Not optional. Not "for big features". Every deletion, every fix, every doc edit.

---

## 2. Architecture

### 2.1 Ownership hierarchy (Aug 2026, unchanged)

```
Admin  ─(seeded from .env)
  └── Page (Facebook shop) ─── single source of ownership
        ├── BusinessProfile
        ├── PageAccount
        ├── ProductUpload[]      (7-state workflow)
        ├── Product[]            (3 vectors, costs)
        ├── Order[]              (self-describing: snapshots customer_name /
        │                         customer_phone / customer_address / payment
        │                         metadata inline — no CustomerProfile join.
        │                         See S8.M9–M12 + S8-CLEANUP.)
        └── ConversationSession[] (psid + last_message_at only —
                                   powers S4.M4 Meta 24-h window enforcement.)
```

*(`CustomerProfile` used to sit under Page in earlier versions of this plan — it's being torn down by the S8-CLEANUP milestones after merchant feedback that trust score / opt-in / session personalisation weren't earning their keep. Cart is likewise deprecated by the S8.M9–M12 direct-order flow.)*

### 2.2 Architecture pattern — Modular Monolith on a Clean-Architecture spine

**One deployable. Layered internally. Split by business domain (bounded context), not by technical layer alone.** Every feature after S0 lands in a module and follows the layer rules within that module.

**The spine — layer rules (enforced in every module):**

```
models.py  →  repositories/  →  services/  →  routers/
(SQLAlchemy)   (all db.query)    (business)    (thin HTTP)
```

- No `db.query()` in routers or `main.py`.
- No business logic outside services.
- Routers do request parsing, auth, ApiResponse wrapping — nothing else.
- Cross-module calls go through **services only**. Never `other_module.repositories.*`. If a router needs data from two modules, the calling module's service composes it.

### 2.3 Bounded contexts — target folder layout

The layout below is authoritative for all new work. The reshape happens in S0 before section-work resumes. Every file has exactly one right home.

```
backend/app/
├── core/                        # cross-cutting, no business logic
│   ├── api_response.py
│   ├── auth.py, cache.py, database.py, settings.py, logger.py
│   ├── circuit_breaker.py       # used by openai_client
│   └── rate_limiting.py
│
├── shared/                      # domain-agnostic helpers
│   └── cost_logger.py, token_estimator.py, meta_utils.py
│
├── integrations/                # every outbound adapter lives here
│   ├── openai_client.py         # single OpenAI entry point (+ circuit breaker + IntentCache)
│   ├── meta_graph.py            # Send API, webhook signature
│   └── arq_queue.py
│
├── modules/                     # bounded contexts, one folder each
│   ├── auth/                    # login, JWT, password reset
│   ├── admin/                   # admin CRUD + dashboards
│   ├── pages/                   # page CRUD, Meta connect, business_profile, page_reply_templates
│   ├── catalog/                 # products, SKU, search, upload pipeline
│   │   ├── repositories/
│   │   ├── services/
│   │   │   ├── upload_state_machine.py     # State Machine (7-state upload)
│   │   │   └── search/                      # 4-layer cascade
│   │   └── routers/
│   ├── customers/               # profile, session, trust score, cart, orders
│   ├── bot/                     # webhook → intent → reply
│   │   ├── repositories/
│   │   ├── services/
│   │   │   ├── guards/                      # Policy chain (runs BEFORE any LLM)
│   │   │   │   ├── message_balance.py
│   │   │   │   ├── bot_enabled.py
│   │   │   │   ├── server_status.py
│   │   │   │   └── psid_rate_limit.py
│   │   │   ├── intent_cascade/              # Chain of Responsibility (Stage 0–4)
│   │   │   │   ├── stage0_exact_cache.py
│   │   │   │   ├── stage1_unnecessary_lookup.py
│   │   │   │   ├── stage2_embedding_cache.py
│   │   │   │   ├── stage3_product_match.py
│   │   │   │   ├── stage4_llm_classify.py
│   │   │   │   └── cascade.py
│   │   │   ├── response_router/             # Strategy + Composer (SRR)
│   │   │   │   ├── products_source.py
│   │   │   │   ├── business_source.py
│   │   │   │   ├── unnecessary_source.py
│   │   │   │   └── router.py
│   │   │   └── page_reply_template_generator.py
│   │   └── routers/
│   └── billing/                 # page_account, purchases, message packs, cost_logs
│
├── models.py                    # single SQLAlchemy file (see rule below)
└── main.py                      # only wires routers
```

**One `models.py` at the app root is intentional.** Splitting SQLAlchemy models across module files is painful because relationships resolve at import time. Revisit only past ~80 tables. Every module imports the model classes it owns; ownership is enforced socially (and by the arch lint in S0.M4), not by file location.

### 2.4 Pattern-to-location map

Named patterns applied only where the plan already demands them. No pattern for pattern's sake.

| Pattern | Lives in | Milestone that introduces it |
|---|---|---|
| Repository | every `modules/*/repositories/` | pre-existing |
| Clean-Architecture layers | every module | pre-existing |
| **Chain of Responsibility** | `modules/bot/services/intent_cascade/` | SRR.M7, SRR.M10 |
| **Strategy + Composer** | `modules/bot/services/response_router/` | SRR.M10 |
| **State Machine** | `modules/catalog/services/upload_state_machine.py` | S7.M1 (refactor during) |
| **Circuit Breaker** | `integrations/openai_client.py` (helper in `core/circuit_breaker.py`) | S9.M3 |
| **Policy / Guard chain** | `modules/bot/services/guards/` | S0.M3 (extraction) |

**Explicitly rejected (do not adopt):**
- Hexagonal / Ports & Adapters — needless ceremony for a FastAPI monolith with one team.
- CQRS / Event Sourcing — DB is the single source of truth; splitting reads and writes buys nothing here.
- Full DDD aggregates / bounded-context messaging — appropriate past 10K merchants, adds ceremony now.
- Microservices — plan targets single EC2 → 4 EC2. Do not split until section 6 sizing forces it.

### 2.5 Module boundary rules (enforced by S0.M4 arch lint)

1. **One module = one bounded context.** A module owns its repositories, services, routers, and the model classes it uses primarily.
2. **No cross-module `repositories.*` imports.** Cross-module reads go through the other module's service.
3. **No direct SDK calls in services.** Any OpenAI call goes through `integrations/openai_client.py`. Any Meta Send goes through `integrations/meta_graph.py`.
4. **`core/` and `shared/` have no business logic.** They are utilities.
5. **`main.py` only wires routers.** No handlers, no queries, no business calls.
6. **Routers stay thin.** Parse → auth → call service → wrap in ApiResponse. That's it.

### 2.6 Runtime stack

- FastAPI + Uvicorn (backend, multi-worker in prod)
- PostgreSQL 16 + `pgvector 0.5+` + `pg_trgm`
- Redis 7 (queue + cache + rate-limit)
- React 18 + Vite + Tailwind v3 + React Query v5
- nginx (reverse proxy + TLS termination)
- Docker Compose (dev) → Docker + systemd (prod, single-host) → k8s (later, only if needed)
- JWT + bcrypt
- OpenAI (embeddings, classification, reply generation, enrichment, complex reasoning)
- **Queue:** ARQ (Redis-backed) for webhook processing, enrichment, sweep jobs
- **Observability:** structlog → Loki (self-hosted) + Sentry (free tier) for errors

---

## 3. Dead-code inventory (delete before the replacement lands)

Every one of these lands in a `chore/*` branch off `develop`, merged with `--no-ff`, before the milestone that replaces it starts. No dead code beside working code.

| Existing code | Where | Why delete | Cleanup branch | Blocks milestone |
|---|---|---|---|---|
| Stage -1 SeedPhrase pg_trgm fuzzy match | `services/intent.py` — `SEED_PHRASES` list + `_seed_phrase_match()` | Replaced by the principled `unnecessary_queries` global cache (SRR.M1) — seeded from JSON with three language columns, capacity-managed, cross-page reuse, LLM-verified on miss. | `chore/S11-remove-seed-phrase-match` | Before S11.M6 (eval harness) |
| Stage 1.5 `UnrecognizedQuery` cache | `models.py::UnrecognizedQuery`, all callers | Replaced by `unnecessary_queries` (SRR.M1) with proper LLM verification, 3 language columns, hit-count-based eviction, and links to per-page reply templates. Old table grew unbounded and had no reply mapping. | `chore/S11-remove-unrecognized-query-cache` | Before S11.M6 (eval harness) |
| Static template replies for `greeting`, `small_talk`, `off_topic` | `services/messenger.py` — `_generic_greeting_reply`, `_generic_off_topic_reply`, response-variation jitter | Replaced by per-page LLM-generated `page_reply_templates` (SRR.M3 – SRR.M5). Every page has its own Bangla-personalised replies, no static templates, no jitter needed. | `chore/S11-remove-static-reply-templates` | Before SRR.M5 (generator trigger) |
| Response-variation jitter tables | wherever `_pick_variant()` lives | Same reason — LLM output is naturally varied. | Same branch as above | Before S11.M5 |
| gpt-4o Stage 2 classifier as primary | `services/intent.py::_llm_classify` model="gpt-4o" | Overkill for classification. gpt-4o-mini matches accuracy at ~10× lower cost. gpt-4o stays reserved for complex business_info reasoning. | `chore/S11-downgrade-classifier-to-mini` | S11.M1 (its own milestone) |

Kept explicitly (do not delete — see section 4):
- Stage 0 `IntentCache` exact-match — zero-cost, faster than any inference.
- Stage 1 `IntentCache` embedding similarity — zero marginal cost.
- Stage 1.5b deterministic product-name match — zero cost, dispatches direct hits before any LLM runs.
- Category anchor detection + price extractor — deterministic.
- All 4 product-search layers — search is not the LLM's job.

Each removal is a **standalone git-flow branch**. Merge to `develop` with `--no-ff` before the corresponding feature branch starts. Never mix removal with the replacement in one branch — it hides regressions.

---

## 4. What we keep and why (short justification per component)

| Component | Keep because |
|---|---|
| `IntentCache` (exact + embedding) | Zero-cost hit, faster than any inference. Wins on repeated messages. |
| Stage 1.5b deterministic product-name match | Zero-cost, dispatches direct product hits before any LLM runs. |
| 4-layer product search cascade | Search is a retrieval problem, not a language-model problem. Stays deterministic + vector. |
| Category anchor + price extractor | Deterministic, well-tested, feeds the LLM's context. |
| OpenAI embeddings (`text-embedding-3-small`) | Vector store is calibrated to 1536 dims. Swapping to a local embedding model degrades search. |
| OpenAI `gpt-4o-mini` for enrichment | One-time write per product; structured output quality matters more than per-call cost. |
| ProductUpload 7-state workflow | Fully working, unrelated to LLM strategy. |
| Trust-score / `bot_enabled` auto-mute | Abuse defence layer that runs *before* the LLM. Keeps costs bounded even under attack. |

---

## 5. Error handling matrix

Every failure mode has a defined behaviour. No silent drops. No 500s reaching the customer.

| Layer | Failure | Detection | Action |
|---|---|---|---|
| Meta webhook | Duplicate message (Meta retries) | `messages.mid` seen in `processed_webhook_ids` (Redis SET, 24h TTL) | Return 200 immediately, do not re-process |
| Meta webhook | Malformed payload | Pydantic validation fails | Log to `system_log`, return 200 (never return 4xx to Meta — it retries) |
| OpenAI | Timeout > 2000ms | `asyncio.wait_for` raises | Circuit breaker: 3 in a row → 60s open → cached deterministic reply in customer language |
| OpenAI | Malformed JSON in structured output | JSON decode fails | Retry once with `temperature=0`, then log to `system_log` and reply with a safe generic message |
| OpenAI | Rate limit (429) | HTTP status | Exponential back-off (1s, 2s, 4s), then cached "we're catching up, please try again" reply in customer language |
| OpenAI | API down | HTTP 5xx or timeout | Cached generic reply + queue message for retry in ARQ |
| Postgres | Deadlock (stock decrement) | `SerializationFailure` | Retry with fresh version stamp up to 3× (optimistic locking already handles this) |
| Postgres | Connection pool exhausted | `TimeoutError` from pool | Log + return 503 to admin API; webhook path queues to Redis instead of failing |
| Redis | Down | Connection error | Log warning, fall back to in-process cache (degraded but functional) |
| Cost cap | Daily USD > threshold | Cron check every 5 min | Alert admin, throttle non-critical LLM calls, keep critical (business_info, order_intent) live |
| Message balance | `messages_remaining == 0` | Webhook gate | Bot goes silent, admin dashboard shows red banner. **Do not** reply with "out of credits" — Meta may throttle the page for suspected spam patterns |
| Page account | `server_status != active` | Webhook gate | Same as above — silent |
| Customer | `bot_enabled == false` (trust_score ≤ -3) | Webhook gate | Silent. No reply. |
| Product upload | CSV > 5 MB or > 10K rows | Gate G1 | Reject whole upload, clear error message to page owner |
| Product upload | Invalid row | Gate G3 | Row → `failed_products`, good rows continue, page owner sees per-row errors |
| Enrichment | LLM normalizer fails on a product | Gate G5 | Row → `failed_products` (stage=adaptive_pipeline), admin retry endpoint |
| Enrichment | Embedding fails | Gate G6 | Row → `failed_products` (stage=storage), admin retry |
| Auth | Expired JWT | Middleware | 401 with clear "please log in again" |
| Auth | Bad password | Login endpoint | 401. Rate limit: 5 attempts per IP per 15 min via Redis |
| Webhook | Meta token expired | 401 from Send API | Admin banner "Reconnect Meta for page X"; bot goes silent for that page |

---

## 6. Concurrency and scale plan (OpenAI-only)

### Cost model — for cost-cap alerts, not for adoption decisions

Assumptions (2026 pricing):

- **gpt-4o-mini classify** — ~150 in + 20 out per call → ~$0.00005 / call uncached, **~$0.00003 with 100% system-prompt cache hit**.
- **gpt-4o-mini reply generation** — ~200 in + 60 out → **~$0.00008 / call**.
- **gpt-4o business_info** — ~600 in + 150 out → **~$0.0025 / call**.
- **text-embedding-3-small** — ~$0.00002 / query (typically cached per-page 24h).

**Projected monthly OpenAI spend by merchant count** (assuming 200 msg/day/merchant, 50% real vs 50% time-passer, `IntentCache` catches ~30% of classify):

| Merchants | Daily messages | Classify $ | Reply $ | business_info $ | Embedding $ | **Total / month** |
|---|---|---|---|---|---|---|
| 10 | 2K | $0.05 | $0.08 | $0.25 | $0.02 | **~$12** |
| 100 | 20K | $0.50 | $0.80 | $2.50 | $0.20 | **~$120** |
| 1K | 200K | $5 | $8 | $25 | $2 | **~$1.2K** |
| 10K | 2M | $50 | $80 | $250 | $20 | **~$12K** |
| 100K | 20M | $500 | $800 | $2500 | $200 | **~$120K** |

That's the price of the LLM. Revenue at 100K merchants is orders of magnitude higher — OpenAI cost stays a small line item, not a strategic decision.

### Cost cap (S9.M4) — daily USD > threshold triggers throttle

- Daily OpenAI spend exceeds the configured cap → non-critical LLM calls (greeting / small_talk / off_topic reply generation) return a cached deterministic reply. Critical (business_info, order_intent, product_search classify) stays live.
- Admin dashboard banner fires within 5 minutes of the crossover. (No email — this project has no SMTP; notifications are in-app only.)
- Cap can be raised in `.env` (`DAILY_LLM_USD_CAP`) and takes effect after container restart.

### Concurrency plan

1. **Redis + ARQ queue in front of the webhook** (S9.M2). Meta needs a 200 within 20s. Actual work runs in workers. Backpressure = Redis depth, not the event loop.
2. **Multi-worker Uvicorn** `--workers=4` on 4 vCPU (S16.M2). Shared state moves to Redis when we go multi-worker (S16.M1).
3. **Async SQLAlchemy** (`AsyncSession` + `asyncpg`) at S16.M3. Blocking DB on the event loop is the #1 latency source under load.
4. **PgBouncer** in front of Postgres (S16.M4). Transaction-mode pool prevents backend slot exhaustion at ~500+ workers.
5. **HNSW `ef_search`** tuning per query — drop to 40 under load, 80 for admin.
6. **OpenAI parallel-connection tuning** — the OpenAI SDK reuses HTTP connections. Set the pool to `workers × 4` per FastAPI process so bursts don't queue on the client side.

### Sizing table

| Merchants | LLM load / day | FastAPI workers | Postgres | Redis |
|---|---|---|---|---|
| 1 – 100 | < 30K classify + < 2K business_info | 2 | Local single / RDS t3.micro | Local |
| 100 – 1K | 100K – 500K classify | 4 | RDS t3.medium | ElastiCache t3.small |
| 1K – 10K | 1M – 5M classify | 8 across 2 EC2 | RDS m5.large + read replica | ElastiCache m5.large |
| 10K – 100K | 10M – 50M classify | 32 across 4 EC2 | RDS m5.2xlarge + 2 read replicas + PgBouncer | ElastiCache cluster mode |

Every transition is a milestone in S16 (section 9).

---

## 7. Bad-user / time-passer / initial-user handling

Handled by **gates first (deterministic, zero LLM cost), then the three-source router (section 12)**. The 50/50 real-vs-time-passer split is a non-issue — worked cost example in section 6.

1. **Greeting / small talk** — Stage 1 hits `unnecessary_queries` global cache → per-page Bangla reply from `page_reply_templates.greeting`. Zero LLM cost from second occurrence onward.
2. **Off-topic (weather, politics, jokes)** — same path; category `off_topic_redirect` in the page's template set.
3. **Abuse / harassment** — Stage 4 LLM classifies as `abuse`; handler decrements `trust_score` by 1. If `trust_score ≤ -3`, `bot_enabled=False`. Reply comes from `page_reply_templates.abuse_redirect`. Existing mute mechanism kept.
4. **Time-passers (same customer sends garbage 3+ times in one session)** — session-state check emits a single emoji + product hook, then stops replying entirely for that session's remaining turns unless a product-relevant query arrives. Zero LLM cost after the third garbage message.
5. **First-time customers** — Stage 1 misses → Stage 4 LLM classifies greeting → `page_reply_templates.welcome` or `introduction` served. Personalised at page-create time from the business form.
6. **Ambiguous queries ("something for my mom")** — Stage 4 LLM classifies as unresolved product intent → clarifying question drawn from `page_reply_templates.not_found_polite`.
7. **Meaningless single words / typos** — Stage 3 deterministic product-name match short-circuits to search; if no match, Stage 4 LLM classifies as unnecessary and the SRR miss-path handles it (SRR.M8).

**What this lets us delete now (see section 3):**
- `UnrecognizedQuery` cache table + logic.
- `SeedPhrase` table + fuzzy match.
- `_generic_greeting_reply`, `_generic_off_topic_reply`, jitter tables.
- Hand-tuned reply-variation logic.

**Guardrails (deterministic, no LLM cost):**
- The gate: `messages_remaining`, `bot_enabled`, `server_status`, `page.llm_enabled`. Guardrails first, LLM second. **A bad actor spamming a muted PSID never touches OpenAI.**
- Trust-score decrement on `abuse` intent — deterministic side effect.
- Session state tracking (last 3 intents, last search results) — gpt-4o-mini reads this as context, doesn't own it.
- Time-passer counter — deterministic, avoids paying OpenAI after the 3rd garbage.
- Rate limit per PSID (Redis token bucket) — hard cap on messages/minute per customer.

**Result:** bad users cost ~$0 because they're gated *before* OpenAI runs.

---

## 8. Git-flow discipline (per milestone — mandatory)

**Every milestone**, without exception, follows this sequence:

1. **Pre-work audit.** Before creating a feature branch, spend 15 minutes reviewing the codebase for anything the milestone will make redundant. Any dead code found becomes a `chore/*` branch **first**.
2. **Cleanup branch.** `git checkout develop && git pull && git checkout -b chore/<what-to-remove>-<milestone-id>`. Remove only the identified dead code. One concern per branch. Commit, PR, merge to `develop` with `--no-ff`.
3. **Feature branch.** `git checkout develop && git pull && git checkout -b feature/<milestone-id>-<slug>`. Build the milestone. Small commits grouped by concern.
4. **Test.** User runs `docker compose up -d` in their terminal (assistant does not touch Docker). Assistant verifies with `curl` and `docker ps`.
5. **Merge.** Once user says "go for next", merge to `develop` with `--no-ff`. Never squash — history matters.
6. **Update the ledger (section 0).** In the same session as the merge, add the milestone / fix to the appropriate table in section 0. Merging without updating the ledger leaves the plan lying about "what's done" — treat the ledger update as part of the merge, not a separate task.
7. **`main`** stays untouched until we're deploying to prod. That's S16 territory.

Branch naming (fixed):
- `feature/S11.M5-llm-reply-generator` — features / additions
- `fix/S9.M1-webhook-dedup-race` — bug fixes
- `chore/remove-seed-phrase-match` — cleanup / dead-code removal
- `docs/S1-update-plan` — docs-only
- `refactor/S16.M3-async-session` — refactors that don't change behaviour

Every merge to `develop`: `git merge --no-ff <branch>`. No fast-forwards. No direct commits to `develop` or `main`. Ever.

**Module placement (mandatory from S0.M3 onward):**
- Every new file lands under `core/`, `shared/`, `integrations/`, or `modules/<context>/` — never in a flat `services/` or `repositories/` (those directories are deleted in S0.M3).
- Every new OpenAI call goes through `integrations/openai_client.py`. Never `import openai` in a service.
- Every new webhook gate is a guard class in `modules/bot/services/guards/`.
- The architecture lint (S0.M4) runs in pre-commit and CI. Violations block the merge.

---

## 9. Roadmap — organized by system section

Every milestone is a single testable unit. Build one → user tests → user says "go for next".

**Milestone ID scheme:** `S<section>.M<num>` — e.g., `S2.M1` = section 2 (Auth), milestone 1.

**Every milestone has three named branches** (created in this order):
- **Audit** — pre-work review (no branch, just look). If dead code is found, spin a cleanup branch.
- **Cleanup branch** (only if dead code found) — `chore/S<sec>-<slug>` off `develop`, merge back with `--no-ff`.
- **Feature branch** — `feature/S<sec>.M<num>-<slug>` off `develop`, merge back with `--no-ff` after user confirms the test passes.

Size legend: **S** ≤ 2h, **M** 2–4h, **L** 4–8h.

**Section index:**

| Section | Title | Milestones |
|---|---|---|
| S0 | Architecture reshape (Modular Monolith spine) — **runs before SRR, S7.M1, S9.M3** | S0.M1 – S0.M4 |
| S1 | Foundations & existing-state verification | S1.M1 – S1.M7 |
| S2 | Auth | S2.M1 – S2.M4 |
| S3 | Admin | S3.M1 – S3.M7 |
| S4 | Page (Facebook shop) | S4.M1 – S4.M7 |
| S5 | SKU catalog | S5.M1 – S5.M3 |
| S6 | Page account & purchases | S6.M1 – S6.M5 |
| S7 | Product upload pipeline | S7.M1 – S7.M5 |
| S8 | End-customer, sessions, cart, orders | S8.M1 – S8.M8 |
| S9 | Bot message flow (webhook) | S9.M1 – S9.M8 |
| SRR | Three-source response router (spec: section 12) | SRR.M1 – SRR.M13 |
| S10 | Product search | S10.M1 – S10.M6 |
| S11 | LLM router (OpenAI hardening + dead-code removal) | S11.M1 – S11.M8 |
| S12 | Smart customer handling (persuasion, upsell, clarification) | S12.M1 – S12.M7 |
| S13 | Multi-language deep support (query-side only; replies are Bangla — section 12) | S13.M1, S13.M3, S13.M4 |
| S14 | Reliability & security | S14.M1 – S14.M16 |
| S15 | Observability & cost tracking | S15.M1 – S15.M11 |
| S16 | Scale & performance | S16.M1 – S16.M15 (M5 retired with the local-LLM removal) |
| S17 | Moat features (deferred) | S17.M1 – S17.M14 |
| S18 | Backlog | Do only if asked |

Dependencies noted per milestone. When a milestone crosses section lines (e.g., S11.M5 unlocks S12), it's called out.

---

### S0 — Architecture reshape (Modular Monolith spine)

**Purpose:** move existing code into the target folder layout from section 2.3 before section-work resumes. Pure directory moves + import fixes + one thin wrapper. Zero behaviour change. Every subsequent milestone drops its code into the right module — this section makes "the right module" exist.

**Order matters.** M1 → M2 → M3 → M4. Each is its own `refactor/*` branch off `develop`, merged with `--no-ff`. Do not interleave with feature work.

**Gate on subsequent sections:** S0 must be fully merged before SRR (introduces new patterns into `modules/bot/`), S7.M1 (upload state machine), and S9.M3 (circuit breaker). S1 (verification-only) may run in parallel with S0.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S0.M1 | `core/` + `shared/` split — move `api_response.py`, `auth.py`, `cache.py`, `database.py`, `settings.py`, `logger.py`, `rate_limiting.py` under `core/`; move `cost_logger.py`, `token_estimator.py`, `meta_utils.py` under `shared/`. Fix all imports. | — | `refactor/S0.M1-core-shared-split` | Backend boots; all existing endpoints respond; grep for old import paths returns zero hits | M |
| S0.M2 | `integrations/` folder — create `integrations/openai_client.py` as the **single** OpenAI entry point (wraps existing SDK calls + IntentCache + placeholder for S9.M3 circuit breaker); pull Meta Graph helpers into `integrations/meta_graph.py`; ARQ wiring into `integrations/arq_queue.py`. All existing OpenAI callers switch to the new client. | `chore/S0-remove-scattered-openai-calls` (once all callers switched) | `refactor/S0.M2-integrations-folder` | `grep -r "^from openai\|^import openai" app/` outside `integrations/` returns zero hits | M |
| S0.M3 | `modules/` skeleton — create `modules/{auth,admin,pages,catalog,customers,bot,billing}/`. Move existing routers / repositories / services into their module (see mapping below). Extract webhook gate checks into `modules/bot/services/guards/` (policy chain). No logic change. | `chore/S0-remove-flat-service-folders` (deletes empty old `services/`, `services_admin/`, `repositories/`, `routers/` after successful migration) | `refactor/S0.M3-modules-skeleton` | Every file lives under `core/`, `shared/`, `integrations/`, `modules/<context>/`, or is `models.py` / `main.py` / `bootstrap.py`. Backend boots. All S1 verifications pass. | L |
| S0.M4 | Architecture lint — add `backend/scripts/arch_lint.py` (grep-based checks: no `db.query()` outside `modules/*/repositories/` or `bootstrap.py`; no cross-module `.repositories.` imports; no `openai`/`meta` SDK imports outside `integrations/`; no business logic in `main.py`). Wire into pre-commit + CI (S16.M9 will pick it up). | — | `refactor/S0.M4-arch-lint` | Intentional violation → lint fails; fixing it → lint passes; documented in `docs/runbooks/arch-lint.md` | S |

**S0.M3 file-mapping reference (existing → target):**

| Existing path | Target module |
|---|---|
| `services/messenger.py`, `services/intent.py` | `modules/bot/services/` |
| `services/search.py`, `services/price_extractor.py` | `modules/catalog/services/search/` |
| `services/ingest.py`, `services/product_upload_enrichment.py`, `services/adaptive/`, `services/batch_enrichment_orchestrator.py`, `services/intelligent_batch_processor.py`, `services/error_classifier.py`, `services/cost_calculator.py`, `services/job_queue_manager.py`, `services/job_tracker_service.py` | `modules/catalog/services/` |
| `services/inventory.py`, `services/orders.py` | `modules/customers/services/` |
| `services/business_profile_service.py`, `services/business_types.py`, `services/llm_activation_service.py` | `modules/pages/services/` |
| `services_admin/*` | `modules/admin/services/` |
| `repositories/business_profile_repo.py`, `repositories/page_repo.py`, `repositories/page_operator_repo.py`, `repositories/page_account_repo.py` | `modules/pages/repositories/` |
| `repositories/product_repo.py`, `repositories/product_upload_repo.py`, `repositories/failed_product_repo.py`, `repositories/adaptive_repo.py`, `repositories/upload_job_repo.py` | `modules/catalog/repositories/` |
| `repositories/admin_repo.py` | `modules/admin/repositories/` |
| `repositories/message_pack_repo.py`, `repositories/product_pack_repo.py`, `repositories/server_tier_repo.py`, `repositories/purchase_repo.py`, `repositories/cost_log_repo.py` | `modules/billing/repositories/` |
| `routers/auth_routes.py` | `modules/auth/routers/` |
| `routers/admin*.py` | `modules/admin/routers/` |
| `routers/page.py`, `routers/page_business_profile.py` | `modules/pages/routers/` |
| `routers/page_products.py`, `routers/page_product_upload.py`, `routers/admin_product_upload.py`, `routers/admin_failed_products.py`, `routers/admin_product_costs.py`, `routers/admin_adaptive.py`, `routers/job_tracking.py` | `modules/catalog/routers/` |
| `routers/admin_message_pack.py`, `routers/admin_product_pack.py`, `routers/admin_server_tier.py`, `routers/admin_page_account.py` | `modules/billing/routers/` |

Anything unlisted stays at the app root (`models.py`, `main.py`, `bootstrap.py`, `schemas.py`, `schemas_admin.py`, `convo_log.py`, `system_log.py`).

**Rules that hold from S0 onward** (repeated for emphasis, enforced by S0.M4):
- Every new file lands in a module. No new files in flat `services/` or `repositories/`.
- Every new OpenAI call goes through `integrations/openai_client.py`.
- Every new webhook gate is a guard class in `modules/bot/services/guards/`.
- Cross-module reads go through services, never through another module's repositories.

---

### S1 — Foundations & existing-state verification

**Purpose:** confirm everything already-shipped still works before writing new code. Zero code changes here — this is a test phase.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S1.M1 | Admin login end-to-end | — | — (test-only) | `POST /auth/admin/login` returns JWT; `GET /admin/me` succeeds | S |
| S1.M2 | Page create + Meta connect | — | — | Admin creates page → Meta creds → Graph API token valid | S |
| S1.M3 | Page owner first login → business profile | — | — | Login → forced to `/page/business-info` → save → dashboard | S |
| S1.M4 | Product upload full cycle | — | — | Full 7-state cycle in UI, product live, `page.llm_enabled=true` | M |
| S1.M5 | Search on seeded catalog | — | — | `POST /page/products/search` with 5 real queries, Layer 1/2/3 hits verified | S |
| S1.M6 | Webhook receive → reply | — | — | Meta webhook tester → bot replies | S |
| S1.M7 | Cost logging sanity | — | — | Every LLM call visible in `/admin/pages/{id}/costs` | S |

If any S1 milestone fails, spin a fix branch immediately: `fix/S1.M<num>-<slug>`.

---

### S2 — Auth

**State today:** admin + page login done. Password reset + refresh pending.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S2.M1 | Rate limit on login (5/15min per IP via Redis) | — | `feature/S2.M1-login-rate-limit` | 6th attempt → 429 | S |
| S2.M2 | Admin-triggered page password reset + all-session invalidation. No email; no page-owner-facing forgot-password page. Admin clicks "Reset Password" for a page → backend generates a fresh random password, saves its hash, increments the page's `session_epoch` (so any currently-authenticated browser/tab for that page immediately becomes invalid on next request), and returns the plaintext ONCE to the admin panel for manual delivery to the page owner. | — | `feature/S2.M2-page-password-reset` (pivoted via `fix/S2.M2-admin-triggered-reset`) | Admin clicks Reset Password → new password shown in modal → previously-logged-in page-owner session gets a 401 on next call. | M |
| S2.M3 | JWT refresh / rotation | — | `feature/S2.M3-jwt-refresh` | Refresh token flow works, old access token invalidated | M |
| S2.M4 | Admin activity log surfaced in UI (queries `system_log`) | — | `feature/S2.M4-admin-activity-log` | Filter by admin + date range in UI | M |

---

### S3 — Admin

**State today:** page CRUD, upload review, product management, SKU CRUD, adaptive tools all done.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S3.M1 | Admin bulk actions (multi-select delete/activate) on Pages | — | `feature/S3.M1-admin-bulk-page-actions` | Multi-select → bulk action → success | M |
| S3.M2 | Admin bulk actions on Products | — | `feature/S3.M2-admin-bulk-product-actions` | Multi-select → activate/deactivate/delete | M |
| S3.M4 | Admin llm-stats endpoint rename (`/admin/local-llm/*` → `/admin/llm/*`) | `chore/S3-rename-local-llm-endpoints` (only if the old routes exist as dead placeholders) | `feature/S3.M4-llm-stats-endpoint` | `/admin/llm/stats` returns exact-match + embedding hit rate | S |
| S3.M5 | Admin llm-stats page (frontend) | — | `feature/S3.M5-llm-stats-frontend` | Daily requests, cost per op, cache hit rate visible | M |
| S3.M6 | Page-owner onboarding tour (Shepherd.js or Intro.js) + "time to first value" metric | — | `feature/S3.M6-onboarding-tour` | New page-owner first login → guided tour; TTFV measured (login → first live product) and dashboarded | M |
| S3.M7 | Empty-state UX for every list view (Pages / Products / Uploads / Orders) | — | `feature/S3.M7-empty-states` | Every empty list shows what to do next, not a blank table | S |

---

### S4 — Page (Facebook shop)

**State today:** register / connect Meta / CRUD done. Reconnect + webhook health pending.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S4.M1 | Reconnect Meta flow (expired access token) | — | `feature/S4.M1-meta-reconnect` | Simulate expired token → reconnect UI works | M |
| S4.M2 | Webhook subscription health-check endpoint | — | `feature/S4.M2-webhook-health-check` | `GET /admin/pages/{id}/webhook-health` reports status | S |
| S4.M3 | Meta webhook signature verification (X-Hub-Signature) | — | `feature/S4.M3-webhook-signature` | Unsigned POST → 401 | S |
| S4.M4 | Meta 24-hour messaging window compliance check | — | `feature/S4.M4-meta-24h-window` | Send outside window → blocked with clear error | M |
| S4.M5 | Meta platform-policy audit + App Review submission package (see Appendix D) | — | `feature/S4.M5-meta-app-review` | `docs/reports/meta-compliance-YYYYMMDD.md` audit; App Review submission accepted for permissions we need (`pages_messaging`, `pages_show_list`, `business_management`) | L |
| S4.M7 | Message-tag classifier (only send with a valid Meta tag outside 24h window) | — | `feature/S4.M7-message-tag-classifier` | Every outbound message outside 24h has a valid tag (`CONFIRMED_EVENT_UPDATE`, `POST_PURCHASE_UPDATE`, `ACCOUNT_UPDATE`) or is rejected | M |

---

### S5 — SKU catalog

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S5.M1 | Auto-seed 12 reference SKU rows on fresh install | — | `feature/S5.M1-sku-autoseed` | `docker compose down -v && up -d` → SKUs exist | S |
| S5.M2 | Historical SKU price change log | — | `feature/S5.M2-sku-price-history` | Edit tier price twice → history visible | M |
| S5.M3 | Admin UI improvements for SKU tables (search + sort) | — | `feature/S5.M3-sku-admin-ux` | Sort by price, filter by active | S |

---

### S6 — Page account & subscription

**Model:** admin-managed subscription. Merchants never buy directly — they contact admin (home page form, WhatsApp, phone) to request a plan. Admin manually attaches a `BundlePack` to a page when creating or editing it, exactly like the Meta connection block. Merchants only *view* their current subscription + available plans (read-only).

**Cross-cutting non-negotiable:** no LLM call may execute for a page without an active subscription. See **S6.M16** — enforced at the `integrations/openai_client.py` boundary + `arch_lint` rule so future call sites inherit the gate automatically.

| ID | Purpose | Feature branch | Test | Size |
|---|---|---|---|---|
| S6.M1 | Daily cron for server_status transitions (`active → grace → lapsed`) | `feature/S6.M1-server-status-cron` | Test with fixed dates → transitions correct | M |
| S6.M3 | Merchant-facing top-up request flow | `feature/S6.M3-merchant-topup-request` | Page owner clicks "top up" → admin sees request | L |
| S6.M5 | Invoice PDF generation | `feature/S6.M5-invoice-pdf` | Purchase → downloadable invoice | M |
| S6.M6 | `BundlePack` SKU (4 tiers) — model with fields per Appendix F.9; admin CRUD at `/admin/packages`; JSON-seeded from `backend/config/subscription_packages.json`; `GlobalConfig` singleton for `grace_period_days` + Bangla halt / grace templates. **Requires DB reset.** | `feature/S6.M6-bundle-pack-sku` | 4 tiers visible on `/admin/packages`; edits persist; JSON re-seed on DB reset | L |
| S6.M10 | **Admin subscription-assignment flow** — `POST /api/admin/pages/{page_id}/subscription {bundle_pack_code, selected_products}` runs `bundle_pack_service.compute_grant()` and applies Appendix F.4 reset to the target `PageAccount` (`server_paid_until = now() + duration_days`, `messages_remaining = messages_granted`, `product_slots_used = 0`, `bot_enabled = true`, `grace_started_at = null`; catalog preserved). Admin page-create form and page-detail view both gain a BundlePack picker + product slider — same UX block as the Meta connection. | `feature/S6.M10-admin-subscription-assign` | Admin picks Growth + slider=150 → page account gets 28 000 msg + 30 days + 150 upload slots atomically | M |
| S6.M11 | SIM cutoff hook — decrements `messages_remaining` on every bot LLM call; hitting 0 → `bot_enabled = false` (HALTED state) and one Bangla halt msg sent if the Meta window is open. | `feature/S6.M11-sim-cutoff` | Burn all messages → next customer msg triggers halt + Bangla notice, bot silent afterward | M |
| S6.M14 | Usage stats service — rolling avg messages/day, peak day, trend from `MessageEvent`. `GET /api/page/usage/stats` returns the record for the page owner's dashboard. | `feature/S6.M14-usage-stats` | Endpoint returns correct avg / peak / trend for a page with 30 days of message events | M |
| S6.M15 | Grace + auto-delete cron — daily APScheduler job: (1) `server_paid_until < now() AND grace_started_at IS NULL` → set `grace_started_at = now()`, `bot_enabled = false`; (2) `grace_started_at + 15 days < now()` → hard delete `PageAccount` + cascade `Product` / `ProductUpload` / `Order` / `MessageEvent`. Adds `grace_started_at TIMESTAMP NULL` on `PageAccount`. **Requires DB reset.** | `feature/S6.M15-grace-auto-delete` | Simulate `grace_started_at = now() - 16 days` → cron deletes it on next run | M |
| S6.M16 | LLM subscription gate (cross-cutting) — `integrations/openai_client.py` grows `require_active_subscription(page_id, kind)`; raises `SubscriptionInactiveError` when the page isn't ACTIVE for the given kind (`bot` / `enrichment` / `admin`). Every OpenAI call site wraps through it. Bot path catches → Bangla halt. Enrichment / admin paths surface `HTTP 402` via `ApiErrorResponse`. `arch_lint` rule fails any `modules/` file that imports `openai` directly. | `feature/S6.M16-llm-subscription-gate` | HALTED page: customer msg → Bangla halt, zero OpenAI cost. GRACE page: product upload → 402. `arch_lint` catches direct openai imports. | L |
| S6.M17 | Page-owner "Plans" page — new sidebar link `/page/plans` renders the 4 packages as read-only menu cards (name, price, duration, product ceiling, messages, cost per message). Bangla-primary copy. Bottom-of-page note: "Contact admin to change your plan." No buy button, no slider — pure marketing surface for merchants. | `feature/S6.M17-page-owner-plans-view` | `/page/plans` renders 4 cards fetched from `GET /api/page/plans`; sidebar link visible for page owners only | S |
| S6.M18 | Page-owner dashboard — subscription cards + state banner. Three inline stat cards on the existing Dashboard (server days / product slots / messages remaining) with amber-at-≤20% / red-at-≤10% colour states, plus a conditional banner: none in ACTIVE, amber HALTED banner ("Contact admin to renew — server valid until X"), red GRACE banner with daily countdown ("Account deletes in N days — contact admin"). Uses M14 + `GET /api/page/subscription/state`. No new components — modifies `Dashboard.jsx` in place. | `feature/S6.M18-dashboard-subscription-cards` | HALTED page owner logs in → amber banner + correct card colours. GRACE page → red banner counts down daily. | M |

#### S6-CLEANUP — remove legacy subscription surface

Lands after M10, M11, M15, M16 are all merged AND user has verified the new BundlePack flow end-to-end. Backend and frontend are separate repos — cut each chore branch off its own `develop`.

| ID | Purpose | Chore branch | Test | Size |
|---|---|---|---|---|
| S6.C1 | Backend — remove legacy 3-SKU surface (`ServerAccessTier` / `ProductPack` / `MessagePack` + repos + services + admin routers + page-catalog router + `bootstrap/legacy_skus.py`). **Requires DB reset.** | `chore/S6.C1-remove-legacy-sku-backend` | Fresh install boots without the 3 old tables; `arch_lint` passes; grep confirms no orphan imports. | M |
| S6.C2 | Backend — remove top-up request surface (`TopUpRequest` model + repo + service + admin & page routers). **Requires DB reset.** | `chore/S6.C2-remove-topup-backend` | `/openapi.json` shows zero top-up paths. | S |
| S6.C3 | Backend — remove legacy `S6.M1` server_status cron once M15 has run clean for a full cycle. | `chore/S6.C3-remove-server-status-cron` | Grep confirms M1 job registration deleted; only M15's cron runs. | S |
| S6.C4 | Frontend — remove `ServerAccessTiers.jsx` / `ProductPacks.jsx` / `MessagePacks.jsx` / `AdminTopUpRequests.jsx` / `PageTopUpRequests.jsx` + their routes / sidebar links / api.js clients. Refactor `PageAccounts.jsx` to show current BundlePack summary instead of legacy SKU selectors. | `chore/S6.C4-remove-legacy-frontend` | Grep confirms zero references to removed pages; sidebar renders clean; `PageAccounts.jsx` shows the new summary. | M |

---

### S7 — Product upload pipeline

**State today:** 7-state workflow, validation, approve/reject, bulk approve, failed audit — all done.

**Target modules (post-S0):** all code lands in `modules/catalog/`. The 7-state workflow is refactored into `modules/catalog/services/upload_state_machine.py` (State Machine pattern) as part of S7.M1 — explicit transitions table + guard functions in one file, not `if/elif` scattered across services. Enrichment orchestration stays in `modules/catalog/services/`; all LLM calls it makes go through `integrations/openai_client.py`.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S7.M1 | Async enrichment queue (approve → ARQ job → SSE progress) | Cleanup done in same branch — `_approve_background` / `_bulk_approve_background` / `asyncio.new_event_loop()` shim deleted in the S7.M1 commit; the "inline" synchronous path never existed as a separate call site, so no dedicated chore branch was needed | `feature/S7.M1-async-enrichment-queue` | Approve upload → runs async → UI polls progress | L |
| S7.M2 | Duplicate product detection (offer merge dialog) | — | `feature/S7.M2-duplicate-detection` | Upload same product twice → merge prompt | M |
| S7.M3 | Batch resubmission for many rejected products | — | `feature/S7.M3-batch-resubmit` | Page owner fixes many rejected at once → all resubmit | M |
| S7.M4 | Cost pre-estimate + merchant confirm (Gate G4 in Appendix B) | — | `feature/S7.M4-upload-cost-preview` | Upload → cost preview → confirm/cancel | M |
| S7.M5 | CSV bulk enrichment via async queue (same as M1 but for CSV path) | — | `feature/S7.M5-csv-async-enrichment` | 500-row CSV → progress bar → all rows LIVE | M |

---

### S8 — End-customer, sessions, cart, orders

**State today:** profile eager-create, session tracking, cart / order flow, trust-score, language lock-in all done.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S8.M1 | Idempotent order creation (unique constraint `(psid, page_id, transaction_id)`) | — | `feature/S8.M1-idempotent-order-create` | Duplicate confirm → single order | S |
| S8.M2 | Cart expiry cron (12h idle) — verify idempotent under APScheduler | — | `feature/S8.M2-cart-expiry-idempotent` | Kill + restart during sweep → no double-expire | S |
| S8.M3 | Order status change → Send API notification to customer | — | `feature/S8.M3-order-status-notify` | Admin marks shipped → customer receives "Your order #123 is shipped" | M |
| S8.M6 | Sliding-window conversation history (last 6 turns) + cheap summarization of older turns | — | `feature/S8.M6-conversation-history` | Turn N sees turns N-1..N-6 verbatim + a rolling summary of N-7 and older. LLM prompt receives structured context. | M |
| S8.M7 | Cross-turn entity memory (structured slots on session: color, price band, category, size) | — | `feature/S8.M7-entity-slots` | Customer says "red, under 500 taka" → both slots persist on `conversation_sessions`. Next turn "any blue ones?" replaces color, keeps price band. | M |
| S8.M8 | Session-context injection into all LLM prompts | — | `feature/S8.M8-context-injection` | Every classify + reply prompt receives last-N-turns + slots; eval accuracy on multi-turn cases improves ≥ 5 pts | M |
| S8.M9 | **COD delivery-charge-first payment prompt.** When a customer confirms product intent on a page with `business_profile.cod_enabled=true`, bot replies with (a) the page's stored payment methods + numbers (from `business_profile.accepted_payment_methods` — bKash / Rocket / etc.) and (b) a strict structured form template asking the customer to advance-pay the delivery charge and reply with `transaction_id` + `payer_phone` (their bKash/Rocket source number) + delivery `name` + `phone` + `address`. Message body is a per-page LLM-generated Bangla template stored in `page_reply_templates` (SRR); until SRR ships, uses a hardcoded seed template. | — | `feature/S8.M9-cod-payment-prompt` | Customer confirms product on COD-enabled page → receives payment number + fill-in form | M |
| S8.M10 | **Structured payment-form reply parser → auto-create self-contained Order.** Bot regex-parses the customer's reply for the form fields, then creates an `Order` row in status `awaiting_admin_review` with everything the order needs baked in: `psid` (audit), `customer_name`, `customer_phone`, `customer_address`, `payment_method`, `payment_transaction_id`, `payer_phone`, `advance_paid_cents`, plus the order items snapshot from S8.M1. **No CustomerProfile lookup** — each order is fully self-describing (see S8.C6). Idempotency uses the S8.M1 unique `(psid, page_id, transaction_id)`. Reply fails validation → bot resends the template with a "please use this exact format" note. | — | `feature/S8.M10-payment-form-parser` | Customer replies with form → order appears in admin queue with all payment + shipping metadata; malformed reply → retry prompt | M |
| S8.M11 | **Admin approve/reject pending-order queue + Meta-window countdown.** New `/admin/orders/pending` (and per-page filter) lists every order in `awaiting_admin_review` with payment metadata, order items, and a live **"messaging window closes in HH:MM"** indicator driven by `ConversationSession.last_message_at + 24 h` (S4.M4). Row turns amber when window < 2h, red when < 30 min, disabled when closed. Two action buttons per row: **Approve** and **Reject**. Reject opens an inline note textarea (mandatory ≥ 5 chars) that becomes the rejection reason threaded to the customer in S8.M12. **Note**: user originally described a 12-hour rule; Meta's actual limit is 24 h, so the countdown honours 24 h (matches S4.M4 enforcement). | — | `feature/S8.M11-admin-order-approval-ui` | Admin sees pending order → clicks Reject → notes required → clicks Approve → status updates + button hides | M |
| S8.M12 | **Approve/reject → end-customer Meta notification.** On approve, bot sends confirmation message (order id + product name + total + advance-paid amount + estimated delivery time + confirmed delivery address from the Order row). On reject, bot sends the admin's rejection note. Both routes only check the S4.M4 24-h window; if window has closed, the send is blocked and the admin UI (S8.M11) surfaces a "window closed — customer will not receive automated notification" warning. Extends S8.M3's generic status-change notify with the specific approve / reject payloads. Messages are per-page templates from `page_reply_templates` (SRR); hardcoded seed used until SRR ships. | — | `feature/S8.M12-order-approve-reject-notify` | Approve → customer receives Bangla confirmation with delivery details; reject → customer receives Bangla rejection reason with admin's note | M |

**S8-CLEANUP — CustomerProfile teardown (user directive, 2026-08-17).**
Per merchant feedback, the per-customer state layer isn't earning its keep: trust scoring, opt-in tracking, session personalisation, per-PSID rate limits, and the admin customers search are all being removed. Orders become fully self-describing (see S8.M10 + S8.C6). `ConversationSession.last_message_at` is the **only** per-conversation datum kept — it's what powers S4.M4's Meta 24-h window enforcement and can't be removed without breaking Meta compliance. Every cleanup below requires a full DB reset because the model changes drop columns / tables.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S8.C1 | Remove opt-in / opt-out (reverses S4.M6). Drop `customer_profiles.opted_in` + `opted_out_at` columns; delete `POST /api/page/customers/{psid}/opt-out` + `POST /api/page/customers/{psid}/opt-in`; remove the opt-in guard from `POST /api/page/messages`. **Meta compliance implication**: without opt-out, a page can theoretically message an opted-out customer inside the 24-h window — the S4.M4 24-h window is still enforced, but there is no user-level "don't message me" flag. Document this in the compliance report from S4.M5 before shipping. | — | `feature/S8.C1-remove-opt-in-tracking` | Send-side gate no longer references opt-in; endpoints 404; DB has no opted_in column | S |
| S8.C2 | Remove trust score + per-customer `bot_enabled`. Drop `customer_profiles.trust_score` + `bot_enabled` columns; remove the webhook silent-mute path; remove the trust-score decrement paths from abuse detection. Cancels planned **S8.M5** (trust-score admin reset) — that milestone is removed from the roadmap on completion of this cleanup. | — | `feature/S8.C2-remove-trust-score` | Abusive PSID no longer auto-muted; webhook processes every inbound; no `trust_score`/`bot_enabled` column in DB | M |
| S8.C3 | Remove language lock-in + any other per-customer session personalisation. Drop the language / preference fields on `ConversationSession` (keep `last_message_at` — see the note above). Language lock-in was pointless anyway: the "Bangla-only replies" non-negotiable (section 1) means every reply is Bangla regardless of the customer's message language, so there was nothing to remember. | — | `feature/S8.C3-remove-language-lockin` | New DB: ConversationSession only has psid, page_id, last_message_at + created_at | S |
| S8.C4 | Drop planned per-PSID rate limit — removes **S8.M4** from the roadmap. Global slowapi rate limits already cap request volume; per-customer buckets add ops complexity without earning back cost. | — | — (no code — roadmap removal only) | S8.M4 row deleted from section 9 | S |
| S8.C5 | Remove admin `/admin/customers` search (reverses S3.M3). Delete `GET /api/admin/customers/search`, the `admin_service.search_customers` code path, and the frontend `/admin/customers` route + sidebar link. Admin support workflow shifts to "search orders by phone / transaction id" (S8.M11 filters). | — | `feature/S8.C5-remove-admin-customer-search` | `/admin/customers` route 404s; sidebar link gone; no `search_customers` in code | S |
| S8.C6 | Drop `CustomerProfile` entirely + snapshot customer fields on `Order`. After C1–C3 land, the only remaining callers are the profile-eager-create hook on the first-message path and the `orders → customer_profile_id` FK. Move `customer_name` / `customer_phone` / `customer_address` onto `orders` as required columns (populated by S8.M10's form parser), drop the FK, drop the `customer_profiles` table + repo + service. `ConversationSession` keeps `(psid, page_id, last_message_at)` unrelated to CustomerProfile. **Cascading updates**: every existing surface that reads customer info from `CustomerProfile` gets rewritten to read from the `Order` row (OrderResponse already includes `customer_name` / `customer_phone` / `customer_address` — mostly a plumbing change). | — | `feature/S8.C6-drop-customer-profile` | New DB: no `customer_profiles` table; existing admin/page order views still show name / phone / address (from Order row) | L |

---

### S9 — Bot message flow (webhook)

**State today:** end-to-end webhook works with the existing 6-stage cascade. Gaps: dedup, queue, structured checkout edge cases.

**Target modules (post-S0):**
- Webhook router: `modules/bot/routers/webhook.py` (thin).
- Guards (message balance, bot_enabled, server_status, PSID rate limit): `modules/bot/services/guards/` — extracted in S0.M3, expanded here.
- Intent cascade: `modules/bot/services/intent_cascade/` (Chain of Responsibility).
- Circuit breaker (S9.M3): implementation lives in `core/circuit_breaker.py`; applied at `integrations/openai_client.py`. Services never touch the breaker directly — they just call the client and see either a real reply or a cached deterministic reply on open circuit.
- ARQ queue (S9.M2): wired via `integrations/arq_queue.py`; job functions live under `modules/bot/services/jobs/`.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S9.M1 | Webhook deduplication (Redis SET of `message.mid`, 24h TTL) | — | `feature/S9.M1-webhook-dedup` | Send same mid twice → processed once | S |
| S9.M2 | ARQ + Redis queue in front of webhook | `chore/S9-remove-inline-webhook-processing` (only after queue proven stable) | `feature/S9.M2-webhook-arq-queue` | Webhook returns 200 in < 500ms; work happens in worker | L |
| S9.M3 | Circuit breaker on OpenAI calls (3 errors → 60s open) | — | `feature/S9.M3-openai-circuit-breaker` | Force 3 OpenAI errors → breaker opens → cached reply returned | M |
| S9.M4 | Cost-cap throttle (daily USD > threshold → block non-critical) | — | `feature/S9.M4-cost-cap-throttle` | Simulate spend > cap → non-critical LLM calls throttled | S |
| S9.M5 | Automated proactive messages (order shipped, delivery scheduled) — Meta 24h window aware | — | `feature/S9.M5-proactive-messages` | Order shipped → customer notified within window | M |
| S9.M6 | Multi-attachment handling | — | `feature/S9.M6-multi-attachment` | Customer sends image + text → both processed | M |
| S9.M7 | Structured checkout form robustness — Bangla number parsing edge cases | — | `feature/S9.M7-checkout-form-hardening` | Parse "৳১,২০০" and "1200 tk" identically | S |
| S9.M8 | Order confirm / reject / cancel — audit for race conditions on stock decrement | — | `feature/S9.M8-order-stock-race-audit` | Two concurrent confirms on last unit → exactly one succeeds | M |

---

### SRR — Three-source response router (spec: section 12)

**The "think and talk" layer.** Adds the global `unnecessary_queries` cache + per-page LLM-generated Bangla `page_reply_templates` + the router that composes products / business / unnecessary answers. Clean-Architecture layout in section 12.7.

Dependencies: SRR.M1 → SRR.M2 → SRR.M3 → SRR.M4 → SRR.M5 → SRR.M6 → SRR.M7. SRR.M8 – SRR.M12 can run in parallel after SRR.M7.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| SRR.M1 | `unnecessary_queries` global table + `UnnecessaryQuery` model + `unnecessary_query_repo` + JSON seed `seed_unnecessary_queries.json` (~200 phrases in 3 languages) + bootstrap upsert | — | `feature/SRR.M1-unnecessary-queries-schema` | Fresh DB → ~200 rows visible; `SELECT * WHERE english='hi'` returns the seed row | M |
| SRR.M2 | `unnecessary_query_service` — Stage 1 lookup (exact match on any of 3 language columns) + increment_hit + eviction on insert-at-capacity (single transaction, `FOR UPDATE SKIP LOCKED`) | — | `feature/SRR.M2-unnecessary-query-service` | Insert row #50001 → oldest low-hit row deleted, count stays at 50K | M |
| SRR.M3 | `page_reply_templates` table + `PageReplyTemplate` model + `page_reply_template_repo` (no JSON seed — LLM-generated per section 12.3) | — | `feature/SRR.M3-page-reply-templates-schema` | Fresh DB has table but zero rows; page create → still zero (generation is deferred) | S |
| SRR.M4 | `page_reply_template_generator` service — reads business_profile → `gpt-4o-mini` structured output → ~16 Bangla rows per page. System prompt enforces English proper-noun preservation. | — | `feature/SRR.M4-template-generator` | Unit test: given a mock business_profile, generator returns valid JSON, all `message_text` in Bangla, product/page names preserved verbatim | M |
| SRR.M5 | Trigger on business-profile first save → ARQ job runs the generator; `pages.reply_templates_regenerate_used` = false; bot cannot activate (`page.llm_enabled` gate holds) until templates exist | — | `feature/SRR.M5-generator-trigger` | Save business form → after ~5s all reply categories are populated for that page | M |
| SRR.M6 | One-lifetime regenerate endpoint + button + confirm dialog + flag flip | — | `feature/SRR.M6-regenerate-lifeboat` | Click regenerate → templates overwritten + button hidden. Second click → 403 | S |
| SRR.M7 | Insert Stage 1 in intent cascade (`unnecessary_queries` global exact-match on 3 language columns) `[cleanup: chore/SRR-stage1-replace-old-cache — verify S11.M3 SeedPhrase + S11.M4 UnrecognizedQuery removals are already merged]` | Requires S11.M3 + S11.M4 merged first | `feature/SRR.M7-intent-stage1` | Message "hi" → Stage 1 hits, no LLM classify call, hit_count increments | M |
| SRR.M8 | Miss-path handler — Stage 4 LLM classify returns `unnecessary` → structured extraction {english, bangla, banglish, category} → insert with eviction → serve page template | — | `feature/SRR.M8-unnecessary-miss-path` | Novel phrase "yo bhai" → LLM extracts variants → row inserted → per-page template served → second identical message → Stage 1 hit | M |
| SRR.M9 | Not-found-polite handler + `not_found_polite_service` — relaxed similar-product search + category-overview fallback + serves `not_found_polite` / `catalog_overview` templates | — | `feature/SRR.M9-not-found-polite` | Query for nonexistent product → polite Bangla reply + top 3 similar. Query for wildly off-catalog product → polite Bangla reply + top categories | M |
| SRR.M10 | `response_router` orchestrator (thin composer, Clean Architecture) — replaces inline routing in `messenger.py` | `chore/SRR-inline-routing-cleanup` (removes inline routing after orchestrator proven) | `feature/SRR.M10-response-router` | All existing intent-cascade tests still pass; router is the single entry point for reply-source decision | M |
| SRR.M11 | Page-owner CRUD API + dashboard UI for their reply templates (list, edit, toggle active, weight) + regenerate button (SRR.M6) | — | `feature/SRR.M11-page-owner-templates-ui` | Page owner edits a template → next matching message uses new text | M |
| SRR.M12 | Admin dashboard for global `unnecessary_queries` (top 100 by hit_count, daily evictions, table size) + admin delete row | — | `feature/SRR.M12-admin-unnecessary-ui` | Admin views top phrases; delete row → next occurrence hits Stage 4 again | M |
| SRR.M13 | Metrics — Stage 1 hit rate, LLM-avoided count, eviction rate, generation cost per page, USD saved | — | `feature/SRR.M13-router-metrics` | `/admin/llm/stats` shows unnecessary-cache hit rate + $ saved | S |

**Depends on:** S11.M1 – S11.M4 (dead-code removal + classifier hardened). **Unlocks:** simplifies S12 (smart handling) — most persuasion/upsell logic now composes with the router.

---

### S10 — Product search

**State today:** all 4 layers, embedding cache, expansion, HNSW indexes, session follow-ups, category anchor, price extractor — done.

**Target modules (post-S0):** all search code lives in `modules/catalog/services/search/` (one file per layer + a `cascade.py` orchestrator). Embeddings requested via `integrations/openai_client.py`. The bot reaches search via `modules/bot/services/response_router/products_source.py` — it calls a catalog **service**, never a catalog repository directly (section 2.5).

Dependencies: S10.M1 → S10.M2 → S10.M3 (harness must exist before tuning). S10.M6 optional, gated on M3 findings.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S10.M1 | Search quality harness (`scripts/search_quality.py`) | — | `feature/S10.M1-search-quality-harness` | 20–30 curated queries → hit@1, hit@3, avg score scoreboard | M |
| S10.M2 | Curated query set (`docs/test_data/search_queries.json`) — Bangla + English + Banglish + indirect | — | `feature/S10.M2-search-query-set` | JSON file with expected top result per query | S |
| S10.M3 | Baseline run + report (dark-theme HTML) | — | `feature/S10.M3-search-baseline-report` | `docs/reports/search-baseline-YYYYMMDD.md` committed | S |
| S10.M4 | Layer 3 weight + `MIN_COMBINED_SCORE` tuning (from harness feedback) | — | `feature/S10.M4-search-layer3-tuning` | Before/after harness scores committed with the weight change | M |
| S10.M5 | Category-anchor group tuning (`_CATEGORY_ANCHOR_GROUPS`) | — | `feature/S10.M5-category-anchor-tuning` | Real-query feedback applied | M |
| S10.M6 | Cross-encoder reranker (`bge-reranker-base`, local, ~500 MB) | — | `feature/S10.M6-cross-encoder-reranker` | Only if S10.M3 shows semantic gaps. +8–15% NDCG@5, +50–100ms | L |

---

### S11 — OpenAI classifier hardening + dead-code removal

The plan for LLM work end-to-end. OpenAI is the only LLM in this system. No local LLM milestones.

**Target modules (post-S0):** classifier hardening lives inside `modules/bot/services/intent_cascade/stage4_llm_classify.py`. Prompt-caching restructure (S11.M2) is a change to how `integrations/openai_client.py` builds the request — static system prompt first, cache-eligible. All eval + cost-report scripts live in `backend/scripts/` (no module, they're ops tools). Dead-code removals (S11.M3, S11.M4, S11.M5) delete files/tables in whichever module they belonged to before S0 — the git-flow chore branch identifies the paths.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S11.M1 | Downgrade Stage 2 classifier from `gpt-4o` to `gpt-4o-mini` | `chore/S11-downgrade-classifier-to-mini` | `feature/S11.M1-mini-classifier` | Eval on 100-message set → accuracy stays within 2 pts of gpt-4o baseline | S |
| S11.M2 | Prompt caching — restructure classify prompt (static system prompt first, OpenAI cache-eligible) | — | `feature/S11.M2-prompt-caching` | Cache-hit rate visible in cost report; per-call cost drops on repeat prompts | S |
| S11.M3 | Remove `SeedPhrase` fuzzy match | `chore/S11-remove-seed-phrase-match` | — (cleanup only) | Fresh DB shows table gone; classifier still handles all 30-message greeting test set | S |
| S11.M4 | Remove `UnrecognizedQuery` cache | `chore/S11-remove-unrecognized-query-cache` | — (cleanup only) | Fresh DB shows table gone; garbage messages classified correctly | S |
| S11.M5 | Remove static reply templates + jitter tables. **Replies come from `page_reply_templates` (SRR.M3 – SRR.M5), not freeform LLM.** | `chore/S11-remove-static-reply-templates` | — (bare cleanup; the replacement lives in SRR) | Fresh install has no static `_generic_*_reply` functions or jitter tables; SRR is the replacement path | S |
| S11.M6 | Locked 100-message eval set + `scripts/llm_eval.py` | — | `feature/S11.M6-llm-eval-harness` | Runs on demand, outputs `docs/reports/llm-eval-YYYYMMDD.md` (dark theme) | M |
| S11.M7 | Weekly OpenAI cost report cron | — | `feature/S11.M7-weekly-cost-report` | `docs/reports/llm-cost-weekly-YYYYMMDD.md` — per-op daily volume + $ | S |
| S11.M8 | Response-appropriateness spot-check UI (admin flags bad replies → next eval set) | — | `feature/S11.M8-reply-flagging-ui` | Admin flags → flag surfaces in eval report | M |

---

### S12 — Smart customer handling (persuasion + upsell + clarification)

**Depends on:** SRR.M10 (response router orchestrator) shipped. All persuasion / upsell / clarification adds new template categories to `page_reply_templates` (per-page, Bangla, LLM-generated at page-create) rather than freeform LLM output at reply time.

**Target modules (post-S0):** new template categories → `modules/pages/` (they're page-owned content). `persuasion_nudges` table + admin CRUD → `modules/admin/`. Ambiguous-query clarifier + catalog-overview + repeat-offender-mute handlers → `modules/bot/services/response_router/` as additional Strategies composed by the router. Post-cart upsell (S12.M5) → `modules/customers/services/` (cart is customer-owned).

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S12.M1 | `persuasion_nudges` table + 30 seeded nudges per language | — | `feature/S12.M1-nudge-table` | Fresh DB has nudges; `/admin/nudges` lists them | S |
| S12.M2 | Nudge injection into off_topic / small_talk / greeting replies | — | `feature/S12.M2-nudge-injection` | 10 off-topic messages → ≥ 3 replies include a nudge | M |
| S12.M3 | Ambiguous query clarification (LLM asks "did you mean X or Y?") | `chore/S12-remove-generic-not-found-reply` | `feature/S12.M3-ambiguous-clarify` | "something for my mom" → clarifying question, not "not found" | M |
| S12.M4 | Catalog overview handler ("what do you sell?" → top categories + sample product) | — | `feature/S12.M4-catalog-overview` | Query → categorized reply with sample products | M |
| S12.M5 | Post-cart upsell (`related_products` view: same category + price band) | — | `feature/S12.M5-post-cart-upsell` | Add to cart → related suggestion appears | M |
| S12.M6 | Repeat-offender minimal reply (3× garbage → emoji + hook → silence) | — | `feature/S12.M6-repeat-offender-mute` | Garbage 3× same session → 3rd reply short, then silence | S |
| S12.M7 | Personalized 2nd-session greeting (uses `customer_profile.name`) | — | `feature/S12.M7-personalized-greeting` | 2nd session for known PSID → name used | S |

---

### S13 — Multi-language deep support

All on OpenAI (`gpt-4o-mini` for detection, embeddings via `text-embedding-3-small`).

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S13.M1 | Per-message language detection (LLM), stored on `conversation_sessions.last_detected_language` | — | `feature/S13.M1-per-message-lang-detect` | Message language stored per turn | S |
| S13.M3 | Bangla-script fuzzy product search | — | `feature/S13.M3-bangla-script-fuzzy` | "সাবান" returns soap products | M |
| S13.M4 | Banglish translit-aware search | — | `feature/S13.M4-banglish-translit-search` | "shabun" returns soap | M |

---

### S14 — Reliability & security (from learning roadmap section 1 + 2)

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S14.M1 | pytest scaffolding + 5 tests on checkout flow | — | `feature/S14.M1-checkout-tests` | `pytest` green locally | M |
| S14.M2 | pytest for intent cascade | — | `feature/S14.M2-intent-tests` | 20 cases covering each stage | M |
| S14.M3 | pytest for search layers | — | `feature/S14.M3-search-tests` | Each layer has at least 3 cases | M |
| S14.M4 | Structured logging via structlog | — | `feature/S14.M4-structlog` | JSONL still valid, keys consistent | S |
| S14.M5 | Sentry integration (free tier) | — | `feature/S14.M5-sentry` | Force unhandled exception → visible in Sentry | S |
| S14.M6 | APScheduler for midnight sweep (idempotent) | `chore/S14-remove-raw-asyncio-sweep` (only after AP runs cleanly) | `feature/S14.M6-apscheduler-sweep` | Kill + restart during sweep window → no double-decrement | M |
| S14.M7 | HTTPS / TLS via nginx + Let's Encrypt + certbot | — | `feature/S14.M7-https-nginx-certbot` | `curl -I https://…` returns valid cert; auto-renew cron in place | M |
| S14.M8 | Meta webhook signature verification (already listed as S4.M3 — link, do once) | — | (see S4.M3) | Unsigned POST → 401 | S |
| S14.M9 | OWASP Top-10 audit of admin + page + webhook routes | — | `feature/S14.M9-owasp-audit` | Report `docs/reports/owasp-audit-YYYYMMDD.md` with fixes | M |
| S14.M10 | Database transaction hardening (order + cart + stock atomic) | — | `feature/S14.M10-db-transactions` | Concurrent order tests pass; deadlocks retried up to 3× | M |
| S14.M11 | Backup + restore drill (pg_dump → S3 daily; test restore quarterly) | — | `feature/S14.M11-backup-restore` | Restore drill succeeds against a fresh DB. RTO target ≤ 4h, RPO target ≤ 24h. See Appendix F. | M |
| S14.M12 | WAL archiving + point-in-time recovery (PITR) | — | `feature/S14.M12-wal-pitr` | WAL shipped to S3 every 5 min; PITR to any timestamp in last 7 days succeeds in a drill. RPO drops to ≤ 5 min. | L |
| S14.M13 | Secret rotation runbook (Appendix F) + tested for OpenAI key + Meta secret + DB password | — | `feature/S14.M13-secret-rotation` | Runbook committed; dry-run rotation completed for each secret; documented in `docs/runbooks/secret-rotation.md` | M |
| S14.M14 | Docker env-var injection (no `.env` files inside containers in prod) | — | `feature/S14.M14-docker-env-injection` | Prod containers receive secrets via `docker run --env-file` from a host-side encrypted store, never a mounted `.env` | M |
| S14.M15 | Replay-attack defence — webhook payload timestamp + nonce window (≤ 5 min) | — | `feature/S14.M15-replay-defence` | Replayed webhook older than 5 min → 401 | S |
| S14.M16 | pytest for stock deduction under concurrent load (specific case from learning roadmap) | — | `feature/S14.M16-concurrent-stock-tests` | 50 concurrent confirms on last unit → exactly 1 succeeds, 49 rejected with clear error | M |

---

### S15 — Observability & cost tracking

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S15.M1 | Admin cost dashboard (Recharts line chart, per-op split, provider split) | — | `feature/S15.M1-cost-dashboard` | Chart, filter by page + op + provider | M |
| S15.M2 | Alert thresholds (message balance < 1000, cost spike > 2× 7d avg) | — | `feature/S15.M2-alert-thresholds` | Admin dashboard banner triggered (in-app only — no SMTP) | M |
| S15.M3 | Log rotation for `logs/messages.jsonl` (nightly gzip, 30-day retention) | — | `feature/S15.M3-log-rotation` | Old logs archived, current file rotated | S |
| S15.M5 | Loki (self-hosted) for log aggregation — optional, only past ~500 merchants | — | `feature/S15.M5-loki-aggregation` | Query logs by page + time range in Grafana | L |
| S15.M6 | Per-page daily cost export CSV | — | `feature/S15.M6-cost-csv-export` | Downloadable per-page monthly CSV | S |
| S15.M7 | Cache hit-rate metric surfaced (IntentCache exact + embedding, query embedding cache) | — | `feature/S15.M7-cache-hit-metrics` | `/admin/llm/stats` shows hit rates | S |
| S15.M8 | Latency percentile dashboard (p50 / p95 / p99 per endpoint) | — | `feature/S15.M8-latency-dashboard` | Chart updates in near-real-time | M |
| S15.M9 | A/B testing infrastructure for prompt variants (assign 50/50, log variant, compare on eval + real KPI) | — | `feature/S15.M9-prompt-ab-testing` | Two prompt variants live simultaneously; per-variant metrics visible in dashboard; winner promoted after significance | M |
| S15.M10 | Webhook failure alert ("5 webhook errors in 10 minutes" → Sentry + admin dashboard banner) | — | `feature/S15.M10-webhook-alert` | Force 5 errors → alert fires within 60s | S |
| S15.M11 | Alternative — evaluate LangSmith or Braintrust for LLM observability (only if home-grown eval becomes unwieldy) | — | `feature/S15.M11-external-llm-obs` | Decision doc; adopt only if home-grown at S11.M6 + S15.M9 can't keep up | M |

---

### S16 — Scale & performance

**Trigger:** each milestone gated on a specific merchant / traffic level. Do not do these before the sizing table (section 6) says you should.

*(S16.M5 was the vLLM prod deployment for a local LLM. Retired — no local LLM in this system.)*

| ID | Purpose | Cleanup branch | Feature branch | Trigger | Test | Size |
|---|---|---|---|---|---|---|
| S16.M1 | Redis migration for query-embedding cache + intent cache | — | `feature/S16.M1-redis-cache-migration` | > 50 merchants OR multi-worker planned | Restart backend → cache survives | M |
| S16.M2 | Multi-worker Uvicorn (`--workers=4`) | — | `feature/S16.M2-multi-worker-uvicorn` | After S16.M1 | Load test → cache/state consistent | M |
| S16.M3 | Async SQLAlchemy migration (`AsyncSession` + `asyncpg`) | `chore/S16-remove-sync-sessions` (removes leftover sync paths after full port) | `feature/S16.M3-async-sqlalchemy` | Latency p95 > 2s under load | Same tests pass; event loop no longer blocked on DB | L |
| S16.M4 | PgBouncer in front of Postgres | — | `feature/S16.M4-pgbouncer` | > 500 concurrent workers | Connection count from FastAPI drops to pool size | M |
| S16.M6 | 100 pages × 10 msg/sec soak test | — | `feature/S16.M6-soak-test` | Before crossing 100 merchants in prod | Perf report; p95 < 2s end-to-end | M |
| S16.M7 | Multi-stage Dockerfile + health checks + restart policy | — | `feature/S16.M7-prod-dockerfile` | Before first prod deploy | `docker inspect` shows healthy + restart=on-failure | S |
| S16.M8 | Cloudflare in front of nginx (free tier) | — | `feature/S16.M8-cloudflare-edge` | Before first prod deploy | HTTPS terminated at edge, origin locked to CF IPs | S |
| S16.M9 | GitHub Actions CI — tests + docker build on push | — | `feature/S16.M9-github-actions-ci` | Before first prod deploy | Green pipeline | M |
| S16.M10 | Postgres query-plan audit (`EXPLAIN ANALYZE` on the top 10 hot queries; add partial + conditional indexes; tune autovacuum) | — | `feature/S16.M10-pg-query-audit` | > 50 concurrent users OR p95 DB latency > 100ms | `docs/reports/pg-query-audit-YYYYMMDD.md` — before/after query times; new indexes committed | M |
| S16.M11 | OpenAI Batch API for non-real-time enrichment (~50% cheaper) | — | `feature/S16.M11-openai-batch-api` | Enrichment volume > 5K products / day | Enrichment jobs submitted in batches; cost per product drops ≥ 40% | M |
| S16.M12 | HNSW index parameter tuning (`ef_construction`, `m` — after `ef_search` in S10 is dialed) | — | `feature/S16.M12-hnsw-param-tuning` | After S10.M4, if latency-recall curve leaves headroom | Before/after harness scores; index rebuild in bootstrap | M |
| S16.M13 | Matryoshka embeddings evaluation (adaptable dimensions — index at 1536, query at 512 for speed) | — | `feature/S16.M13-matryoshka-eval` | After S16.M12 exhausts HNSW tuning | Report: recall vs latency at 1536 / 1024 / 768 / 512 dims. Adopt only if recall drop < 3% at meaningful speed win. | L |
| S16.M14 | Zero-downtime deploy — blue/green or rolling behind nginx | — | `feature/S16.M14-zero-downtime-deploy` | Before first prod deploy at > 10 merchants | Deploy during load test → no dropped webhooks | M |
| S16.M15 | Cloudflare Workers for edge rate-limit + geo-block (optional) | — | `feature/S16.M15-cf-workers-edge` | After Cloudflare in place (S16.M8) + abuse observed | Malicious geos throttled at edge | M |

---

### S17 — Moat features (deferred, high-effort)

Order by ROI. All greenfield. Do not touch until S11–S16 stable.

| ID | Purpose | Cleanup branch | Feature branch | Test | Size |
|---|---|---|---|---|---|
| S17.M1 | OpenAI fine-tune of `gpt-4o-mini` on 2–5K real CueBee Bangla/Banglish messages (supervised fine-tuning API) | — | `feature/S17.M1-openai-finetune` | Eval accuracy on our locked set improves ≥ 5 pts over base `gpt-4o-mini` | L |
| S17.M2 | Customer analytics for merchants (top searches, cart abandonment, unanswered queries) | — | `feature/S17.M2-merchant-analytics` | Dashboard tab in page owner UI | L |
| S17.M3 | Proactive messaging campaigns (opt-in required, Meta 24h window aware) | — | `feature/S17.M3-proactive-campaigns` | Test campaign delivered within window | L |
| S17.M4 | WhatsApp Cloud API adapter (abstract "send message" interface) | — | `feature/S17.M4-whatsapp-adapter` | Same core, WhatsApp delivery works | L |
| S17.M5 | Voice notes via OpenAI Whisper API | — | `feature/S17.M5-voice-whisper` | Voice note → bot replies to transcript | L |
| S17.M6 | Image understanding via gpt-4o Vision (search by photo) | — | `feature/S17.M6-image-search` | Send image → top match returned | L |
| S17.M7 | Recommendation engine (embedding-based, "customers who bought X also liked Y") | — | `feature/S17.M7-recommendations` | Recommendations appear in search results | L |
| S17.M8 | Churn prediction / customer health score for merchants (login freq, order volume, LLM usage) | — | `feature/S17.M8-churn-prediction` | Weekly health-score sent to admin; low-score merchants trigger a re-engagement flow | L |
| S17.M9 | Collaborative filtering layer on top of embedding search (co-purchase signal) | — | `feature/S17.M9-collab-filtering` | "Also bought" ranked reweighting; NDCG@5 improves on eval | L |
| S17.M10 | Content-based recommendations using existing product embeddings | — | `feature/S17.M10-content-recs` | Homepage "you might like" per session | L |
| S17.M11 | BanglaBERT integration for Bangla tokenization / segmentation (only if fine-tune S17.M1 needs it) | — | `feature/S17.M11-banglabert` | Bangla search recall improves ≥ 5 pts on Bangla-only harness subset | L |
| S17.M12 | Bangla synonym dictionary for search expansion | — | `feature/S17.M12-bangla-synonyms` | Curated Bangla synonym file feeds `query_expansion.py`; recall +3–8% | M |
| S17.M13 | Prompt-engineering deep dive — chain-of-thought templates, `response_format: json_schema` on every structured call, systematic few-shot placement | — | `feature/S17.M13-prompt-engineering` | Eval accuracy on hard cases improves ≥ 5 pts | M |
| S17.M14 | Cohort analysis / retention curves (weekly cohort of new customers by page, retention 1w / 4w / 12w) | — | `feature/S17.M14-cohort-analysis` | Cohort table in merchant analytics; export CSV | M |

---

### S18 — Backlog (do only if asked)

- Kubernetes migration (only past 10K merchants and single-host prod actually falling over)
- Cross-encoder distillation (custom-trained reranker on our query data)
- Merchant self-serve onboarding wizard
- Multi-currency billing (if we expand beyond BDT)
- Cohort analysis / retention curves

---

## 10. Learning roadmap integration

Every item from `/Projects/Python/CueBeeTest/docs/learning-roadmap.html` has been folded into the milestones above. Cross-reference:

| Roadmap card | Milestone(s) |
|---|---|
| Database migrations (Alembic) | **Deliberately not adopted** — replaced by full DB reset per non-negotiables. |
| Automated testing | S14.M1 + S14.M2 + S14.M3 + S14.M16 (concurrent stock) |
| Secrets management | `backend/CLAUDE.md` `.env` rules + S14.M13 (rotation) + S14.M14 (docker env injection) + Appendix F |
| OpenAI cost control | S9.M4 + S11.M7 + S15.M2 + S16.M11 (Batch API) |
| Background task reliability (APScheduler) | S14.M6 |
| HTTPS + SSL | S14.M7 |
| Structured logging & observability | S14.M4 + S14.M5 + S15.M1 + S15.M10 (webhook alert) |
| Input validation / security | S4.M3 (webhook signature) + S2.M1 (rate limit) + S14.M9 (OWASP audit) + S14.M15 (replay defence) |
| Proper DB transactions | S14.M10 |
| Webhook reliability / dedup | S9.M1 + S9.M2 + S8.M1 |
| Payment gateway (bKash / SSLCommerz) | **Not implemented — manual payment only** (S6.M3 top-up request + admin approval). See section 11. |
| Async architecture deep dive | S16.M3 |
| Prompt engineering / evals | S11.M6 + S10.M1 – S10.M3 + S15.M9 (A/B) + S17.M13 (deep dive) |
| Advanced vector search | S10.M4 – S10.M6 + S16.M12 (HNSW params) + S16.M13 (matryoshka) |
| Conversational state management | S8.M6 + S8.M7 + S8.M8 |
| Bangla NLP depth | S13.M1 – S13.M4 + S17.M1 (fine-tune) + S17.M11 (BanglaBERT) + S17.M12 (synonyms) |
| LLM evaluation | S11.M6 + S10.M1 + S15.M9 + S15.M11 (external option) — reports in `docs/reports/` |
| Prompt caching | S11.M2 |
| PostgreSQL performance | S16.M3 + S16.M4 + S16.M10 (query-plan audit) |
| Message queue architecture | S9.M2 + S16.M1 |
| Production Docker | S16.M7 + S16.M14 (zero-downtime) |
| CDN | S16.M8 + S16.M15 (CF Workers) |
| CI/CD | S16.M9 |
| Backup / DR | S14.M11 + S14.M12 (WAL / PITR) + Appendix F |
| Fine-tuning | S17.M1 |
| Customer analytics | S17.M2 + S17.M14 (cohort analysis) |
| Proactive outreach | S9.M5 + S17.M3 |
| Multi-channel (WhatsApp) | S17.M4 |
| Voice / image | S17.M5 + S17.M6 |
| Recommendation engine | S17.M7 + S17.M9 (collab filtering) + S17.M10 (content-based) |
| SaaS pricing | Product work; tracked in a separate business doc |
| Customer onboarding | S3.M6 (tour) + S3.M7 (empty states) |
| Churn prediction | S17.M8 |
| Meta platform compliance | S4.M4 + S4.M5 + S4.M6 + S4.M7 + Appendix D |

---

## 11. What we deliberately do NOT do

- **No image search v1.** Text only. (Image search re-enters as S17.M6 in the moat section, gated on real demand.)
- **No stock tracking at catalog level.** Merchants don't keep it fresh; stale "out of stock" is worse than none.
- **No per-merchant CSV column mappers.** One canonical schema (Appendix B). Non-matching files are rejected.
- **No S3 for images.** Postgres holds text; Facebook posts hold images.
- **No non-English catalogs.** Enrichment translates.
- **No `ALTER TABLE`, no Alembic** (see non-negotiables).
- **No local LLM for embeddings.** Vector store calibrated to OpenAI 1536-dim.
- **No local LLM for product enrichment.** Structured-output quality of gpt-4o-mini matters more than the ~$0.001/product cost.
- **No hand-written greeting/off_topic/small_talk replies** (deleted in S11.M5 cleanup).
- **No `UnrecognizedQuery` cache** (deleted in S11.M4 cleanup).
- **No `SeedPhrase` fuzzy match** (deleted in S11.M3 cleanup).
- **No Alembic re-adoption without an explicit conversation.** Full reset stays.
- **No Kubernetes** until we're past 10K merchants and a single-host prod actually falls over.
- **No LLM-freeform replies for time-passers.** Every unnecessary-query reply comes from `page_reply_templates` (see section 12). The LLM only classifies + verifies + normalizes; it does not write reply text at reply time.
- **No non-Bangla replies.** Bot replies are always in Bangla, with English proper nouns kept as-is (product names, brand names, page name, category strings, phone numbers, URLs, transaction IDs). See section 12.
- **No automatic re-generation of page reply templates.** One initial generation on first business-profile save. Page owner gets exactly one lifetime "regenerate" for a real business pivot. After that, per-row manual edits only.
- **No S13.M2 (reply-language-matches-query-language).** Superseded by section 12's Bangla-always rule.
- **No automated payment gateway (bKash / SSLCommerz / Stripe / cards).** Payment is manual by design: page owner sends money to the admin out-of-band (bKash / bank transfer / cash) and submits an S6.M3 top-up request or lets the admin record a purchase directly on the PageAccounts screen. Admin verifies the transfer and approves. No IPN callback, no auto-charge, no saved cards, no auto-renew. S6.M4 was removed on 2026-08-16 to lock this in.

---

## 12. The three-source response router (products / business / unnecessary)

This section is the "how the bot thinks and talks" architecture. It sits between the webhook (section S9) and the search cascade (section S10). Milestone breakdown lives in section 9 under the **SRR** group.

### The three sources — one router picks one

Every message that survives the guardrails (section 7) gets answered from exactly one of three sources:

| Source | When | Answer material |
|---|---|---|
| **Products** (per-page) | LLM classify → `product_search` | `products` table for the page (existing 4-layer search in S10) |
| **Business info** (per-page) | LLM classify → `business_info` | `business_profiles` table for the page (existing) |
| **Unnecessary** (LLM-verified, globally cached, per-page reply) | Query matches `unnecessary_queries` OR LLM classify → any of greeting / small_talk / off_topic / abuse / etc. | Curated per-page Bangla text from `page_reply_templates` |

### Two new tables

#### 12.1 `unnecessary_queries` — global cache, one row per logical query

```
id                   PK
english              text     -- e.g., "how are you"
bangla               text     -- e.g., "কেমন আছেন"
banglish             text     -- e.g., "kemon achen"
category             text     -- greeting / small_talk / off_topic / abuse / weather / joke / identity_probe / other
hit_count            int      default 0
last_matched_at      timestamp
verified_by_llm_at   timestamp
created_at           timestamp
```

- **Global**, not per-page. A phrase LLM-verified as unnecessary for one page counts as unnecessary for every page.
- **One row = one logical query in all three language variants.** Not three rows per query.
- **Exact-match indexes** on all three language columns. Optional trigram for near-match if `pg_trgm` shows real value in production.
- **Capacity cap:** `UNNECESSARY_QUERIES_MAX_ROWS = 50000` (in `.env`). Roughly 25 MB at 500 bytes/row — trivial for Postgres, real Bangla small-talk vocabulary is well under this.
- **Eviction policy:** when a new row would exceed capacity, delete the row with the lowest `hit_count`; tiebreak by oldest `last_matched_at`. LRU-of-least-useful.
- **Seed on Docker up:** `backend/sql/seed_unnecessary_queries.json` → bootstrap.py upserts on `(english)` as the natural key. Fresh install has ~200 curated common phrases so the bot never pays LLM cost for "hi" / "hello" / "কেমন আছেন" on day one.

#### 12.2 `page_reply_templates` — per-page, Bangla only

```
id                   PK
page_id              FK
category             text     -- greeting / welcome / introduction / off_topic_redirect / not_found_polite / catalog_overview / abuse_redirect / cart_empty / order_thanks
message_text         text     -- always Bangla; English proper nouns preserved
active               bool     default true
weight               int      default 1     -- for random pick when a category has multiple variants
created_at, updated_at
```

- **Per-page.** Every page has its own set. No global fallback (a page without templates cannot activate the bot — enforced by `page.llm_enabled` gate).
- **Always Bangla.** No language column. English proper nouns (product names, brand names, page name, category strings, phone / URL / transaction ID) are preserved verbatim via the generation prompt.
- **Category set is fixed** (enum in code). Adding a new category requires code + prompt change, not an operator hot-fix. Keeps the surface small and testable.
- **Weight** — random-weighted pick when a category has multiple variants, so replies feel less templated.

### 12.3 How templates are created (LLM-generated, one-time)

`page_reply_templates` are NOT seeded from JSON. They are LLM-generated the first time the page owner saves their business profile.

**Trigger:** `POST /page/business-info` (first save, i.e., `business_profile.is_active_first_save == false → true`) enqueues an ARQ job `generate_page_reply_templates(page_id)`.

**Generator service** (`services/page_reply_template_generator.py`):

1. Reads the page's `business_profile` (name, category, products sold, delivery info, tone hints, etc.).
2. Calls `gpt-4o-mini` with structured JSON output requesting 2 variants per category × ~8 categories ≈ 16 rows.
3. System prompt enforces the rules:
   - Bangla-only reply text.
   - Preserve English proper nouns exactly as given.
   - Warm, friendly, respectful. Never sarcastic, never blame the customer.
   - Reference the page's business context where it makes sense ("Rakib's Grocery-এ স্বাগতম!").
4. Validates JSON, inserts rows via `page_reply_template_repo`.
5. Cost per generation: ~16 completions × $0.00008 ≈ **$0.0013 per page setup**. Trivial.

**No auto re-generation** on business-profile edits. If the page owner tweaks their delivery area, templates do not regenerate — they might contain the old area verbatim, but that's an edit for the page owner.

### 12.4 One-lifetime regenerate ("business pivot" lifeboat)

`pages.reply_templates_regenerate_used  bool  default false`

- Page owner sees a **"Regenerate reply messages"** button in the dashboard if the flag is `false`.
- Clicking it → confirm dialog ("this will overwrite all your reply templates; you cannot do this again") → runs generator → sets flag to `true`.
- After the flag is `true`, the button disappears. Row-by-row manual edits are the only path.
- Admin has no override. The lifeboat is one-time by design; anything more is a paid support ticket at the business layer, not a self-service feature.

### 12.5 The runtime flow (updated intent cascade)

```
webhook message
 └▶ gates (bot_enabled, server_status, messages_remaining, trust_score, per-PSID rate limit)
 └▶ attachment redirect
 └▶ try_resolve_followup (existing session-memory logic)
 └▶ STAGE 0  IntentCache per-page exact-match          (0 cost — existing)
 └▶ STAGE 1  unnecessary_queries GLOBAL exact-match on any of (english, bangla, banglish)  (0 cost — NEW)
       hit → pick reply from page_reply_templates by (page_id, category, weight)
              → hit_count++ ; last_matched_at = now
              → send reply. STOP.
 └▶ STAGE 2  IntentCache per-page embedding similarity  (existing)
 └▶ STAGE 3  deterministic product-name exact match     (existing, 0 cost)
 └▶ STAGE 4  LLM classify — gpt-4o-mini
       ├─ product_search  → S10 4-layer search
       │     ├─ ≥1 result: normal reply
       │     ├─ 0 results: relaxed retry (category anchor, threshold dropped)
       │     │     ├─ ≥1 similar:  page_reply_templates.category=not_found_polite + top 3 similar
       │     │     └─ 0 similar:   page_reply_templates.category=catalog_overview + sample per top category
       │     └─ never rude, never blame customer, always polite
       │
       ├─ business_info   → answer from business_profiles (existing)
       │
       └─ unnecessary     → LLM structured output: {english, bangla, banglish, category}
             1. Check row count vs UNNECESSARY_QUERIES_MAX_ROWS.
             2. If at cap: evict row with lowest hit_count (tiebreak oldest last_matched_at).
             3. Insert new row.
             4. Pick reply from page_reply_templates by (page_id, category).
             5. Send reply.
```

### 12.6 Politeness / never-misbehave guarantees

- Every reply to `not_found_polite`, `catalog_overview`, `abuse_redirect`, `off_topic_redirect` comes from `page_reply_templates` (page-owner-curated Bangla text).
- The bot does NOT freeform-generate reply text at reply time. LLM at Stage 4 only classifies + verifies; the reply comes from the DB.
- No sarcasm, no blame, no "invalid query" language ever. Enforced structurally by pulling from a curated table.
- Trust-score decrement on `abuse` is a deterministic side effect; the reply itself stays polite.

### 12.7 Module layout for this feature (post-S0)

Ownership follows section 2.3. `unnecessary_queries` is consumed by the bot at reply time → its repo + service live in `modules/bot/`. `page_reply_templates` are per-page content that the page owner CRUDs → repo + service + owner router live in `modules/pages/`. The **response router itself** and its three source Strategies live in `modules/bot/services/response_router/`. The intent cascade lives in `modules/bot/services/intent_cascade/`.

```
models.py                                    # single file at app root (section 2.3)
  ├── UnnecessaryQuery        (global)
  └── PageReplyTemplate       (per-page)

modules/bot/
  ├── repositories/
  │   └── unnecessary_query_repo.py          (find_by_any_lang, insert_with_eviction, increment_hit, top_by_hits)
  ├── services/
  │   ├── intent_cascade/                    # Chain of Responsibility
  │   │   ├── stage0_exact_cache.py
  │   │   ├── stage1_unnecessary_lookup.py   # SRR.M7 — hits unnecessary_query_repo
  │   │   ├── stage2_embedding_cache.py
  │   │   ├── stage3_product_match.py
  │   │   ├── stage4_llm_classify.py         # SRR.M8 miss-path structured output
  │   │   └── cascade.py                     # orchestrator
  │   ├── response_router/                   # Strategy + Composer (SRR.M10)
  │   │   ├── products_source.py             # → calls catalog service
  │   │   ├── business_source.py             # → calls pages service (business_profile)
  │   │   ├── unnecessary_source.py          # → calls pages service (reply templates)
  │   │   └── router.py                      # thin orchestrator, single entry point
  │   ├── unnecessary_query_service.py       # Stage 1 lookup, capacity + eviction policy
  │   ├── not_found_polite_service.py        # SRR.M9 — relaxed similar-product search + catalog fallback
  │   └── page_reply_template_generator.py   # LLM-driven initial generation + one-shot regenerate (SRR.M4)
  └── routers/
      └── webhook.py                         # thin — delegates to intent_cascade

modules/pages/
  ├── repositories/
  │   └── page_reply_template_repo.py        (list_by_page, pick_by_category, upsert_batch)
  ├── services/
  │   └── page_reply_template_service.py     (pick + weighted random; called by unnecessary_source.py via service boundary)
  └── routers/
      └── page_reply_templates.py            # page-owner CRUD + regenerate endpoint (SRR.M11)

modules/admin/
  ├── services/
  │   └── unnecessary_query_admin_service.py # admin view / delete / top-N by hits
  └── routers/
      └── admin_unnecessary_queries.py       # admin view / stats (SRR.M12)

integrations/openai_client.py                # every LLM call in this feature goes through here
```

**Cross-module contract:** `modules/bot/.../unnecessary_source.py` reads reply templates by calling `modules/pages/services/page_reply_template_service.py` — it does **not** import `page_reply_template_repo` directly. This is the section 2.5 boundary rule in practice.

### 12.8 Cost expectations

- **Page setup:** ~$0.0013 per page (one generation of ~16 template rows).
- **Regenerate lifeboat:** ~$0.0013 per use, max once per page.
- **Novel unnecessary-query miss** (LLM classify + verify + 3-language extraction, one structured call): ~$0.00008. Amortizes to ~$0 across all subsequent hits for the same phrase across all pages.
- **Cached unnecessary-query hit:** $0. No LLM call. This is the whole point.
- Expected steady-state effect: ≥ 70% of small-talk / off-topic / greeting messages should hit Stage 1 within a month of production. At that point, only the truly novel phrases pay any LLM cost.

### 12.9 Error-handling additions to section 5

| Layer | Failure | Detection | Action |
|---|---|---|---|
| Generator (ARQ job) | LLM returns invalid JSON | Pydantic validation fails | Retry once with `temperature=0`; on second failure, log to `system_log` + admin banner "Templates missing for page X, use Regenerate" |
| Generator | OpenAI down | HTTP 5xx / timeout | Retry via ARQ backoff (3 tries over 15 min). Page cannot activate bot until succeeds — `page.llm_enabled` gate holds. |
| Stage 1 lookup | DB slow | Query > 200ms | Add exact-match indexes + monitor; if it stays slow after S16.M10, consider materialized view |
| Eviction | Race between two workers inserting at capacity | Row count check + insert not atomic | Use `INSERT … ON CONFLICT … + DELETE … WHERE id IN (SELECT id FROM unnecessary_queries ORDER BY hit_count ASC LIMIT 1)` inside a single transaction with `FOR UPDATE SKIP LOCKED` |
| Reply picker | No templates found for (page_id, category) | Empty pick | Fall back to a *hard-coded* Bangla emergency reply ("ধন্যবাদ! একটু পরে আবার চেষ্টা করুন।") + `system_log` alert; page owner must regenerate |

---

## Appendix A — SKU reference values

Prices are `price_cents = BDT × 100`. Auto-seeded in S5.M1.

### Server Access Tiers (3 rows)

| display_name | catalog_max | price_cents | duration_days |
|---|---|---|---|
| Basic | 200 | 65000 | 30 |
| Growth | 700 | 100000 | 30 |
| Pro | 2000 | 175000 | 30 |

### Product Packs (4 rows)

| display_name | product_slots | price_cents |
|---|---|---|
| 50 Product Slots | 50 | 15000 |
| 100 Product Slots | 100 | 25000 |
| 500 Product Slots | 500 | 100000 |
| 1,000 Product Slots | 1000 | 150000 |

### Message Packs (5 rows)

| display_name | messages | price_cents |
|---|---|---|
| 5,000 Messages | 5000 | 85000 |
| 20,000 Messages | 20000 | 290000 |
| 50,000 Messages | 50000 | 700000 |
| 100,000 Messages | 100000 | 1250000 |
| 200,000 Messages | 200000 | 2200000 |

Codes are auto-generated — do not supply them.

---

## Appendix B — CSV upload contract

Canonical column schema every merchant uploads against.

### Accepted formats
`.csv` (UTF-8), `.xlsx` (first sheet), `.json` (array of objects). Max 5 MB, max 10K rows.

### Column schema

| Column | Required | Type | Constraint |
|---|---|---|---|
| `product_name` | Yes | string | 3–200 chars, English |
| `price` | Yes | number | > 0, ≤ 10,000,000 BDT |
| `category` | Yes | string | 0–100 chars |
| `stock` | Yes | int | ≥ 0 |
| `description` | Yes | string | 0–2000 chars |
| `post_link` | Yes | URL | http/https, `facebook.com` domain |
| `discount_price` | No | number | > 0 and < `price` |
| Other columns | No | any | Passed through into `attributes` JSONB |

Column names normalized (lowercase, spaces / hyphens → underscore). Unknown columns captured under `attributes`, not rejected.

### Six validation gates

| Gate | Level | Failure |
|---|---|---|
| G1 | File — extension / size / row count | Whole upload rejected |
| G2 | Column — required present, no duplicates | Whole upload rejected |
| G3 | Row — types + constraints + per-page dedup | Bad rows → `failed_products`; good rows continue |
| G4 | Cost pre-estimate + merchant confirm | Deferred — see S7.M4 |
| G5 | Adaptive normalize — JSON schema + truncation-repair | Row → `failed_products` (stage=adaptive_pipeline) |
| G6 | Storage — vector dim + unique constraint + transaction | Row → `failed_products` (stage=storage) |

---

## Appendix C — Non-obvious operational notes

- **`docker compose down -v && up -d` is the reset.** Bootstrap handles extensions, indexes, admin sync. No product fixture is seeded. **User runs this in their terminal, assistant does not.**
- **`.env` is read-only for the assistant.** See `backend/CLAUDE.md`.
- **Every schema change is followed by** `docker compose down -v && up -d`. Bootstrap rebuilds everything.
- **`gpt-4o-mini`** = classify + reply generation + product enrichment / normalization. **`gpt-4o`** reserved for complex reasoning (business_info, structured order-intent extraction). Correct model per call in `cost_logs`.
- **Embedding dim is 1536** (`text-embedding-3-small`).
- **Generated HTML reports use a dark theme by default** (per `backend/CLAUDE.md`).

---

## Appendix D — Meta platform compliance checklist

Every item below is delivered in **S4.M5** (Meta platform audit + App Review submission). Meta can shut down every merchant we serve with one policy strike — treat this appendix as a hard checklist, not guidance.

### Permissions we request in App Review

| Permission | Why we need it |
|---|---|
| `pages_messaging` | Send / receive Messenger messages on behalf of the page |
| `pages_show_list` | List a page owner's pages during onboarding |
| `business_management` | Access to Business Manager entities for token refresh |
| `pages_manage_metadata` | Set up webhook subscriptions for a page |

### The 24-hour messaging window

- **Standard window:** we can reply freely for 24h after the customer's last message.
- **Outside the window:** every outbound message must carry a Message Tag. Valid tags for our use cases:
  - `CONFIRMED_EVENT_UPDATE` — reminders about a confirmed order / delivery.
  - `POST_PURCHASE_UPDATE` — order status changes (shipped, delivered, refunded).
  - `ACCOUNT_UPDATE` — account changes the customer requested.
- **Never tag-abuse.** Promotional content outside the window is a policy strike. Tag classifier in **S4.M7** enforces this.

### Opt-in / opt-out (S4.M6)

- A customer sending a message counts as opt-in *for that thread only*.
- Broadcast / campaign messages require an explicit opt-in row (`(page_id, psid, opted_in_at, source)`).
- Every outbound broadcast checks the opt-in table. No opt-in → drop the send, log it.
- Customer types "STOP" / "বন্ধ" / "unsubscribe" → immediate `opted_in=False`, all future broadcasts blocked.

### Content restrictions

- No solicitation of financial info, government IDs, or health data in Messenger.
- No prohibited categories (adult, weapons, tobacco, etc.) — enforced at product upload validation (extend Gate G3).
- No misleading claims / fake urgency in reply templates.

### Rate limits (Meta's, not ours)

- ~200 messages / second / page (Messenger Send API).
- Batch or throttle bulk sends to stay well under (target 50/sec/page).

### App Review submission package (produced in S4.M5)

- Screencast: end-to-end flow (customer message → bot reply → cart → order confirmation).
- Written use case per permission.
- Test-user credentials that reproduce the flow.
- Privacy policy URL + terms URL (public, referenced from the CueBee marketing site).

### Ongoing compliance operations

- Monthly review of Meta's policy diff (they change quarterly).
- Quarterly audit of outbound message tags — sample 100 sends, verify tag matches purpose.
- Webhook subscription health-check (S4.M2) runs daily; a dropped subscription = zero messages received, silent failure otherwise.

---

## Appendix E — Suggested learning order (from the retired `learning-roadmap.html`)

Not binding — the actual order is decided by cost reports (section 6) and observed pain. Kept here as a sensible default cadence if nothing else forces the order.

| Month | Focus | Milestones |
|---|---|---|
| Month 0 — Foundation | Modular Monolith reshape (must land before SRR / S7.M1 / S9.M3) | S0.M1, S0.M2, S0.M3, S0.M4 |
| Month 1 — Survival | HTTPS, 5 checkout tests, OpenAI cost cap, docker env-var injection | S14.M7, S14.M1, S11.M7, S9.M4, S14.M14 |
| Month 2 — Reliability | APScheduler sweep, structured logs, Sentry, DB transactions hardened | S14.M6, S14.M4, S14.M5, S14.M10 |
| Month 3 — AI quality | Eval harness, prompt caching, dead-code removal, mini classifier | S11.M1, S11.M2, S11.M3, S11.M4, S11.M5, S11.M6 |
| Month 4 — Search excellence | Search harness, category tuning, per-message language detection, three-source router foundations | S10.M1, S10.M2, S10.M3, S10.M4, S13.M1, SRR.M1, SRR.M2 |
| Months 5–6 — Scale prep | Webhook queue (ARQ), Redis cache, multi-worker, CI/CD, backups | S9.M2, S16.M1, S16.M2, S16.M9, S14.M11 |
| Months 7–9 — Moat build | WhatsApp adapter, merchant analytics, proactive campaigns, start collecting fine-tune data | S17.M4, S17.M2, S17.M3, then log-mining for S17.M1 |
| Months 10–12 — Market dominance | OpenAI fine-tune of `gpt-4o-mini` on real Bangla/Banglish conversations, image search, recommendation engine, churn model | S17.M1, S17.M6, S17.M7, S17.M8 |

Reasoning behind the order (from the retired doc): **survival** items break the business if missing (HTTPS, cost cap). **Reliability** items keep customers trusting us. **AI quality** turns the product from "seems to work" to "proven to work". **Scale prep** is invisible until it isn't. **Moat features** create the gap competitors need years to close.

---

## Appendix F — Secret rotation + backup / restore runbooks

### G.1 Secret rotation (delivered in S14.M13)

**Trigger events:** key leaked, operator left, quarterly rotation, or platform-mandated (Meta / OpenAI).

**Secrets under rotation:**

| Secret | Location today | Rotation steps | Downtime |
|---|---|---|---|
| Admin password | `.env` `ADMIN_PASSWORD` | Update `.env` → `docker compose down && up -d` (bootstrap re-syncs on boot) | ~30s |
| Postgres password | `.env` `POSTGRES_PASSWORD` | Bring down app → `ALTER ROLE cuebee WITH PASSWORD '…'` → update `.env` → up | ~1min |
| OpenAI API key | `.env` `OPENAI_API_KEY` | Create new key in OpenAI dashboard → update `.env` → `docker compose restart backend` → revoke old key | 0 (rolling restart) |
| Meta app secret | `.env` `META_APP_SECRET` | Rotate in Meta Developer console → update `.env` → restart → verify webhook signature (S4.M3) still verifies | ~1min |
| Meta page access token | `page_meta_credentials` table (per page) | Re-run OAuth flow for the page (S4.M1 reconnect); token is per-page, not global | 0 for other pages |
| JWT secret | `.env` `JWT_SECRET` | **Invalidates every active session.** Update `.env` → restart → all users must re-login | ~1min + user impact |

**Leak response (fast path):**
1. **Revoke first, rotate second.** Every hour a leaked key stays valid is spend or exposure.
2. Enumerate what's touched:  logs? git? Slack? A screenshot?
3. Rotate the secret.
4. Audit `cost_logs` for anomalies from the leak window.
5. Post-mortem in `docs/runbooks/incidents/YYYY-MM-DD-<key>-leak.md`.

**Prevention (already in place):**
- `.env` is `.gitignore`d and never committed.
- `backend/CLAUDE.md` forbids the assistant from editing `.env`.
- Docker in prod uses `--env-file` from an encrypted host-side store, not a mounted `.env` (S14.M14).

### G.2 Backup / restore (delivered in S14.M11 + S14.M12)

**Targets:**
- **RTO (Recovery Time Objective):** ≤ 4 hours — how long we're allowed to be down.
- **RPO (Recovery Point Objective):** ≤ 24 hours daily backups; ≤ 5 minutes with WAL / PITR (S14.M12).

**Daily backup:**
- Cron 03:00 BDT: `pg_dump -Fc cuebee | gpg --encrypt --recipient <ops-key> | aws s3 cp - s3://cuebee-backups/db/$(date +%Y-%m-%d).sqlc.gpg`
- Retention: 30 daily, 12 monthly, 5 yearly.
- Monitor: alert if last backup > 26h old.

**WAL archiving (S14.M12):**
- `archive_command = 'aws s3 cp %p s3://cuebee-backups/wal/%f'`
- WAL segment ships every 5 minutes even if no traffic.
- PITR possible to any timestamp within the last 7 days.

**Restore drill (quarterly, required):**
1. Spin fresh EC2 + fresh Postgres.
2. `aws s3 cp s3://cuebee-backups/db/<latest>.sqlc.gpg - | gpg --decrypt | pg_restore -d cuebee_restore`
3. If PITR: replay WAL to target timestamp.
4. Point a copy of the app at the restored DB. Run S1.M1 – S1.M7 verifications.
5. Time the whole thing. If total > RTO, escalate.
6. Log outcome in `docs/reports/restore-drill-YYYY-Q<n>.md`.

**Untested backups don't exist.** The drill isn't optional.

---

## Appendix F — Subscription package spec (locked 2026-08-18)

**Full four-tier commercial plan for CueBee.** Every price, quota, ratio, and lifecycle rule below is the source of truth for section-6 (S6) implementation. All values are admin-editable via `BundlePack` CRUD (no code deploy needed to change any number).

Verified against 2026 OpenAI pricing, Hetzner CPX21 Singapore infra, and BD-market SME affordability.

### F.1 — Package matrix

| | **Trial** | **Starter** | **Growth** | **Pro** |
|---|---|---|---|---|
| Price | **৳800** | **৳6,000** | **৳11,000** | **৳20,000** |
| Duration | 2 days | 30 days | 30 days | 30 days |
| Max products (slider max) | 20 | 100 | 300 | 1,000 |
| Base messages (slider at max products) | 500 | 10,000 | 25,000 | 75,000 |
| Bonus ratio (msg per skipped product) | +10 | +25 | +20 | +10 |
| Messages at 0 products (slider min) | 700 | 12,500 | 31,000 | 85,000 |
| Cost per message (min–max slider) | ৳1.14–1.60 | ৳0.48–0.60 | ৳0.35–0.44 | ৳0.24–0.27 |
| Target daily message load | Testing only | ≤ 300/day | 300–800/day | 800–2,400/day |
| Purchase limit | None (unlimited) | None | None | None |
| Payment | Cash / bKash / bank (0% fees) | Same | Same | Same |

**Design principle:** the cost-per-message ladder gets cheaper as you buy larger. Trial ৳1.14+/msg → Starter ৳0.48+/msg → Growth ৳0.35+/msg → Pro ৳0.24+/msg. This is the natural anchoring incentive — no restrictions, no forced upgrades, the math itself pulls heavy users up-tier.

### F.2 — Slider mechanic

Every package (including Trial) exposes a slider on the purchase page. Merchant can **decrease** product count from the package max; each skipped product converts to bonus messages at that tier's ratio. **They cannot increase products beyond the max** — that's what defines the tier.

**Runtime formula (`purchase_service`):**
```
messages_granted = base_messages + (max_products - selected_products) × msg_per_skipped_product
upload_slots_granted = selected_products
duration_granted = duration_days
```

**Slider UI rules:**
- Default position: **max products** (as advertised on the card)
- Increment: **1** (drag or type any integer 0 → max_products)
- Live update as they drag: products / messages / cost-per-message
- Live projection: "At your recent traffic of X msg/day, this will last ~Y days"

### F.3 — Lifecycle (three states + hard delete)

Every page account transitions through three states:

```
ACTIVE                HALTED                        GRACE                    DELETED
bot ON        →       bot OFF                →     bot OFF              →   hard-deleted
msg > 0               msg = 0                       server_paid_until         page + products
server valid          server still valid            has expired               + orders + all
                      (no delete threat)            15-day countdown          history wiped
```

**State transitions:**

| From | Trigger | To | Effect |
|---|---|---|---|
| ACTIVE | `messages_remaining == 0` | HALTED | `bot_enabled = false`, Bangla halt message sent, dashboard shows amber banner. Products, admin login, dashboard all intact. |
| ACTIVE | `server_paid_until < now()` (edge: they didn't burn messages but 30 days passed) | GRACE | `bot_enabled = false`, `grace_started_at = now()`, red deletion countdown banner starts. |
| HALTED | `server_paid_until < now()` | GRACE | `grace_started_at = now()`, banner switches from amber to red with day countdown. |
| GRACE | Any package purchased | ACTIVE | `grace_started_at = null`, `bot_enabled = true`, quotas set per new package, catalog preserved. |
| HALTED | Any package purchased | ACTIVE | `bot_enabled = true`, quotas reset from new package, catalog preserved. |
| GRACE | `grace_started_at + 15 days < now()` | DELETED | Hard delete: `PageAccount`, `Product` rows, `ProductUpload` history, `Order` history, `MessageEvent` history. Meta connection stays intact (`.env` read-only) — page can re-onboard as brand new. |

**Concrete lifecycle example (matches the user's clarification):**

- Day 1 — buy Starter (৳6,000, 30 days, 10,000 msg)
- Day 20 — messages hit 0 → HALTED. Bot off. Amber banner: "Messages finished — buy again to resume. Your server is still valid until day 30."
- Day 21–29 — no deletion threat, products & dashboard intact, bot silent
- Day 30 — server expires → GRACE. Red banner: "Account deletes in 15 days. Buy any package to keep your products."
- Day 31–44 — daily countdown banner
- Day 45 — no purchase made → hard delete
- Any purchase between day 20 and day 45 → back to ACTIVE, catalog preserved

**Grace-period timing rule (locked):** grace's 15-day countdown always starts at `server_paid_until`, NOT at `messages_remaining = 0`. If a merchant burns messages on day 5, they still get days 5–30 of HALTED + days 30–45 of GRACE. The merchant paid for 30 days of server presence — they get all 30 regardless of when messages ran out.

**No compromise on the 15-day delete window** — hard delete, no recycle bin, no manual restore. Merchant repurchase during grace is the only recovery path.

### F.4 — Assignment reset rule (locked)

When admin assigns a new package to a page (whether from ACTIVE, HALTED, or GRACE state), the new package fully **replaces** the current one — no rollover, no proration:

- `server_paid_until` = `now() + new_package.duration_days` (previous unused server days discarded)
- `messages_remaining` = `messages_granted` from `compute_grant()` (previous unused messages discarded)
- `upload_slots_remaining` = `upload_slots_granted` from `compute_grant()` (previous slot counter reset to full)
- `product_slots_used` = 0 (fresh upload budget for the new cycle)
- `bot_enabled` = true
- `grace_started_at` = null
- **Catalog products are preserved** — existing `Product` rows are not touched

**Example:** Admin assigns Starter on day 1 → merchant uses 8,000 messages by day 15 → admin assigns Growth on day 15. From day 15 forward: 30 fresh days of Growth (until day 45), 25,000 fresh messages, 300 fresh upload slots. The 2,000 unused Starter messages and 15 unused Starter days are gone. Existing catalog products stay live.

### F.5 — Dashboard banners per state

| State | Banner colour | Text (Bangla) | English translation |
|---|---|---|---|
| ACTIVE, > 20% quota | none | — | — |
| ACTIVE, ≤ 20% quota | Amber | "মেসেজ শেষ হয়ে আসছে — অ্যাডমিনের সাথে যোগাযোগ করুন" | Messages running low — contact admin |
| ACTIVE, ≤ 10% quota | Red | "মেসেজ প্রায় শেষ — এখনই অ্যাডমিনের সাথে যোগাযোগ করুন" | Messages nearly gone — contact admin now |
| HALTED | Amber | "সেবার মেয়াদ শেষ — অ্যাডমিনের সাথে যোগাযোগ করুন। সার্ভার [তারিখ] পর্যন্ত বৈধ।" | Service ended — contact admin. Server valid until [date]. |
| GRACE | Red | "সার্ভার শেষ — X দিনে সব ডেটা মুছে যাবে। এখনই অ্যাডমিনের সাথে যোগাযোগ করুন।" | Server expired — all data will be deleted in X days. Contact admin now. |

X in the GRACE banner counts down daily (15 → 1 → 0). At day 0 the auto-delete cron runs.

**No Meta notifications sent** for state changes — dashboard is the sole channel. Merchants log in to check status and contact admin.

### F.6 — Unit economics — full profit analysis

**Assumptions:**
- Infra: Hetzner CPX21 Singapore, allocation per merchant = 2,240 BDT/mo (1 merchant, all fixed cost on them) → 925 BDT/mo (20 merchants, cost amortised)
- OpenAI (worst case, cold cache launch): 0.17 BDT/msg
- OpenAI (realistic, 3 months in): 0.06 BDT/msg
- OpenAI (best case, 6+ months mature cache): 0.022 BDT/msg
- Product enrichment (worst / realistic / best): 2.0 / 0.8 / 0.2 BDT per product

#### Trial — ৳800

| Scenario | Msg cost | Upload | Fixed (2 days) | Total | Profit |
|---|---|---|---|---|---|
| Worst, 1 merch, slider at max (20 prod, 500 msg) | 85 | 40 | 149 | 274 | **৳526 ✓** |
| Worst, 1 merch, slider at 0 (0 prod, 700 msg) | 119 | 0 | 149 | 268 | **৳532 ✓** |
| Realistic, 5 merch, avg 500 msg | 30 | 16 | 73 | 119 | ৳681 |
| Best, 20 merch, avg 500 msg | 11 | 4 | 62 | 77 | ৳723 |

#### Starter — ৳6,000

| Scenario | Msg cost | Upload | Fixed | Total | Profit |
|---|---|---|---|---|---|
| Worst, 1 merch, slider at max (100 prod, 10k msg) | 1,700 | 200 | 2,240 | 4,140 | **৳1,860 ✓** |
| Worst, 1 merch, slider at 0 (0 prod, 12.5k msg) | 2,125 | 0 | 2,240 | 4,365 | **৳1,635 ✓** |
| Realistic, 5 merch, avg 8k msg | 480 | 80 | 1,100 | 1,660 | ৳4,340 |
| Best, 20 merch, avg 6k msg | 132 | 20 | 925 | 1,077 | ৳4,923 |

#### Growth — ৳11,000

| Scenario | Msg cost | Upload | Fixed | Total | Profit |
|---|---|---|---|---|---|
| Worst, 1 merch, slider at max (300 prod, 25k msg) | 4,250 | 600 | 2,240 | 7,090 | **৳3,910 ✓** |
| Worst, 1 merch, slider at 0 (0 prod, 31k msg) | 5,270 | 0 | 2,240 | 7,510 | **৳3,490 ✓** |
| Realistic, 5 merch, avg 20k msg | 1,200 | 240 | 1,100 | 2,540 | ৳8,460 |
| Best, 20 merch, avg 15k msg | 330 | 60 | 925 | 1,315 | ৳9,685 |

#### Pro — ৳20,000

| Scenario | Msg cost | Upload | Fixed | Total | Profit |
|---|---|---|---|---|---|
| Worst, 1 merch, slider at max (1000 prod, 75k msg) | 12,750 | 2,000 | 2,240 | 16,990 | **৳3,010 ✓** |
| Worst, 1 merch, slider at 0 (0 prod, 85k msg) | 14,450 | 0 | 2,240 | 16,690 | **৳3,310 ✓** |
| Realistic, 5 merch, avg 60k msg | 3,600 | 800 | 1,100 | 5,500 | ৳14,500 |
| Best, 20 merch, avg 45k msg | 990 | 200 | 925 | 2,115 | ৳17,885 |

**Every tier, every slider position, every scenario: worst-case profit clears the ৳500 floor for Trial and ৳1,000 floor for paid tiers.** ✓

### F.7 — Profit at scale (annual projections, realistic scenario)

| Steady-state mix (monthly) | Revenue/mo | Cost/mo | Profit/mo | Annual profit |
|---|---|---|---|---|
| 5 Trial + 10 Starter + 4 Growth + 1 Pro | ৳90,000 | ৳25,900 | **৳64,100** | ৳769,200 |
| 3 Trial + 8 Starter + 6 Growth + 3 Pro | ৳138,400 | ৳36,800 | **৳101,600** | ৳1,219,200 |
| 2 Trial + 5 Starter + 8 Growth + 5 Pro | ৳221,600 | ৳57,300 | **৳164,300** | ৳1,971,600 |

At mature-cache (best case) with 20 merchants weighted mid-tier: **~৳2.3M/year net profit**.

### F.8 — Verified pricing sources

- OpenAI gpt-4o-mini: $0.15/1M input, $0.60/1M output (Aug 2026 confirmed)
- Hetzner CPX21 Singapore: $12.60/mo (3 vCPU / 4 GB / 80 GB NVMe)
- Contabo Cloud VPS S (fallback): $7.49/mo (4 vCPU / 8 GB / 200 GB NVMe)
- AWS EC2 t3.medium Mumbai (evaluated, rejected for launch): ~$42.50/mo w/ GST — fails ৳1,000 profit floor at 1 merchant

### F.9 — Admin panel config surface

Every field below is editable via `BundlePack` admin CRUD (`/admin/packages`). Zero code deploy needed to change any pricing.

**Per-package fields:**

| Field | Trial | Starter | Growth | Pro |
|---|---|---|---|---|
| `code` (immutable) | `trial` | `starter` | `growth` | `pro` |
| `name` | Trial | Starter | Growth | Pro |
| `price_bdt` | 800 | 6,000 | 11,000 | 20,000 |
| `duration_days` | 2 | 30 | 30 | 30 |
| `base_messages` | 500 | 10,000 | 25,000 | 75,000 |
| `max_products` | 20 | 100 | 300 | 1,000 |
| `msg_per_skipped_product` | 10 | 25 | 20 | 10 |
| `is_active` (show on purchase page) | true | true | true | true |
| `sort_order` (display order) | 1 | 2 | 3 | 4 |

**Global settings (single-row config):**
- `grace_period_days = 15` (locked; changing this changes the delete window for all merchants)
- `halt_message_bangla = "সেবার মেয়াদ শেষ — রিচার্জ করুন"`
- `grace_message_bangla_template = "সার্ভার শেষ — {days} দিনে সব ডেটা মুছে যাবে। এখনই রিচার্জ করুন।"`

### F.10 — Implementation checklist (S6 milestones)

Order of implementation:

1. **S6.M6** — `BundlePack` + `GlobalConfig` model + admin CRUD + JSON-seeded 4 packages. **Requires DB reset.**
2. **S6.M10** — admin subscription-assignment flow: `POST /api/admin/pages/{page_id}/subscription` + page-create form + page-detail "Assign / Change Subscription" button. Uses `bundle_pack_service.compute_grant()` + F.4 reset.
3. **S6.M14** — usage stats service (`GET /api/page/usage/stats` — avg msg/day, peak, trend from `MessageEvent`).
4. **S6.M11** — SIM cutoff hook (msg=0 → `bot_enabled = false` + Bangla halt msg).
5. **S6.M15** — daily cron: server expires → set `grace_started_at`; `grace_started_at + 15 days` → hard delete `PageAccount` + cascade catalog / orders / events.
6. **S6.M16** — LLM subscription gate at `integrations/openai_client.py::require_active_subscription(page_id, kind)`; `arch_lint` rule forbids direct `openai` imports in `modules/`.
7. **S6.M17** — page-owner `/page/plans` read-only menu-card page + sidebar link.
8. **S6.M18** — page-owner Dashboard cards + state banner (in-place edits to `Dashboard.jsx`).

**After user verifies end-to-end, run S6-CLEANUP:**

9. **S6.C1** (backend) — remove legacy 3-SKU surface + `bootstrap/legacy_skus.py` + `/api/page/catalog/*`.
10. **S6.C2** (backend) — remove `TopUpRequest` model + admin & page top-up routers.
11. **S6.C3** (backend) — remove legacy `S6.M1` server_status cron after M15 has run clean for a full cycle.
12. **S6.C4** (frontend) — remove legacy 3-SKU + top-up React pages + routes + sidebar links + api.js clients; refactor `PageAccounts.jsx`.

**Cross-cutting non-negotiable (locked from M16 onward):** no LLM call executes for a page unless that page is ACTIVE for the relevant call kind. Enforced at the integration boundary + `arch_lint`. Applies to bot classifier, product enrichment, embeddings, adaptive search, unnecessary-queries router, template generation, and any future OpenAI call site.

### F.11 — Endpoints added by the S6 refactor

All endpoints return `ApiResponse` (`ok()` / `paginated()`) or raise `HTTPException` per the response-wrapper non-negotiable.

**Admin surface (already shipped in M6):**

| Method | Path | Purpose |
|---|---|---|
| GET    | `/api/admin/bundle-packs`      | List all packages (paginated + filters) |
| POST   | `/api/admin/bundle-packs`      | Create a package |
| GET    | `/api/admin/bundle-packs/{id}` | Fetch one package |
| PATCH  | `/api/admin/bundle-packs/{id}` | Update package fields |
| DELETE | `/api/admin/bundle-packs/{id}` | Delete a package |

**Admin subscription-assignment (M10):**

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/admin/pages/{page_id}/subscription` | Assign / renew / change a page's subscription. Body: `{bundle_pack_code, selected_products}`. Applies F.4 reset atomically. |

**Page-owner (merchant) surface — read-only:**

| Method | Path | Milestone | Purpose |
|---|---|---|---|
| GET | `/api/page/plans`               | M17 | List active packages for the merchant's read-only Plans page (`is_active=true`, sorted by `sort_order`) |
| GET | `/api/page/usage/stats`         | M14 | Returns `{avg_msg_per_day, peak_day_msg, trend, last_cycle_total_msg}` for the Dashboard cards |
| GET | `/api/page/subscription/state`  | M18 | Returns `{state, package_name, messages_remaining, product_slots_used, server_paid_until, grace_started_at, days_until_delete}` — feeds Dashboard cards + state banner |

**Cross-cutting behaviour changes (no new endpoints, but existing ones gain new failure modes from M16):**

- Every LLM-backed endpoint (bot webhook, `/api/page/uploads/enrich`, `/api/page/uploads/estimate-cost`, admin search endpoints that hit OpenAI) may return **HTTP 402 Payment Required** via `ApiErrorResponse` when the subscription gate blocks the call.
- The bot webhook (`POST /webhook`) silently returns the Bangla halt message when the page is HALTED — the customer sees the halt text, not an HTTP error.

### F.12 — Infra decision (DEFERRED)

**Current state (Aug 2026):** development + early testing runs on the developer's **local PC exposed via ngrok**. This is the "Stage -1" pre-production environment — no hosting cost, no infra commitment yet.

**Production infra choice deferred** to a later decision, to be made before commercial launch to real paying merchants. When the time comes, evaluate against these constraints:

- Must clear worst-case ৳1,000 profit floor at 1 merchant (see F.7 unit economics)
- Must run the existing `docker-compose.yml` unchanged
- Location should minimise latency to BD Meta users (Singapore / Mumbai region preferred)

**Options evaluated in the Aug 2026 pricing analysis (retained for reference when we revisit):**
- Hetzner CPX21 Singapore ($12.60/mo, 3 vCPU / 4 GB / 80 GB NVMe) — clears the ৳1,000 floor at 1 merchant with ~৳1,860 worst-case profit on Starter
- Contabo Cloud VPS S Singapore ($7.49/mo, 4 vCPU / 8 GB / 200 GB NVMe) — cheapest, clears the floor with ~৳2,470 profit at 1 merchant, noisier neighbours
- AWS EC2 t3.medium Mumbai (~$42.50/mo) — fails the floor at 1 merchant (loss ৳1,930); would need ≥ 5 merchants before breaking even at current pricing

**Impact on section 1's "AWS only" non-negotiable:** unresolved — needs revisiting when this decision is made. Any infra choice above meets all other constraints (docker-compose portable, Meta latency acceptable from all three).

**All profit numbers in F.7 use the Hetzner infra allocation (2,240 BDT/mo at 1 merchant) as the working assumption for "what worst-case looks like on realistic paid infra."** If we launch on Contabo the numbers improve; on AWS they degrade until multi-merchant scale.

---

## Appendix G — What was in `learning-roadmap.html` (retired 2026-08-14)

The HTML file at `/Projects/Python/CueBeeTest/docs/learning-roadmap.html` has been folded into this plan and can be deleted. Every card in that document maps to a milestone or appendix here — see section 10 for the full mapping. Nothing from that document is lost.

Reason for retirement: two sources of truth for "what to build" was one too many. The learning roadmap was framed as a personal skills plan; this plan is framed as an execution plan. Skills follow execution — you learn what you need for the milestone in front of you.
