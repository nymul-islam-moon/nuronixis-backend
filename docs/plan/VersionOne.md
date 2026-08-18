# CueBee v1 — Shipped + Pending

Single source of truth for the v1 launch. Read top-to-bottom. Each item has a status, a short explanation, and (for pending items) an acceptance line so a future Claude session can pick it up cold.

**How to resume in a future session:**

> "Complete the pending items from `backend/docs/plan/VersionOne.md`"

Claude will read this file, walk the pending list top-to-bottom, cut a git-flow feature branch per item, ship it, merge with `--no-ff`, and tick the box.

**Legend:** `[x]` shipped · `[ ]` pending · `[~]` partially shipped · `[×]` deferred to v2

---

## Ground rules (non-negotiable, apply to every commit)

- **git-flow only** — feature branch off `develop`, merged with `--no-ff`. Never commit directly to `develop` or `main`.
- **Single-line commit messages** — `type(scope): summary`. No HEREDOC bodies.
- **No Claude author or co-author** — every commit authored solely by the user.
- **Never touch Docker** — user runs the stack. Claude only reads (`docker ps`, `docker logs`, `curl`).
- **Any DB schema change = full DB reset** — user runs `docker compose down -v && docker compose up -d`. No `ALTER TABLE`, no Alembic.
- **arch_lint must stay green** — `python3 scripts/arch_lint.py` returns `OK — 0 violations` after every commit.
- **No `§` symbol** — write "section 6.1", never "§6.1".
- **Backend + frontend are separate git repos** — cut each branch off its own `develop`.

---

## Section 0 — Modular monolith architecture

**What it is:** the codebase is split into `app/core/` (framework helpers), `app/shared/` (cross-cutting utils), `app/integrations/` (OpenAI + Meta SDKs), and `app/modules/{auth,admin,pages,catalog,customers,bot,billing}/` (bounded contexts). arch_lint enforces the boundaries.

- [x] **S0.M1** — split legacy `core/` into `core/` + `shared/`
- [x] **S0.M2** — single OpenAI client in `integrations/`
- [x] **S0.M3** — every file relocated into its bounded-context module
- [x] **S0.M4** — arch_lint script + pre-commit wiring + all violations fixed

---

## Section 1 — Verification pass on existing built state

**What it is:** every earlier milestone that shipped without a user smoke-test needs a read-through against the current code. Any drift discovered gets a small `fix/*` branch. This is a QA sweep, not new feature work.

- [ ] **S1.M1 – S1.M7 verification sweep** — read each S1 requirement in `cuebee_master_project_plan.md` (search for `S1.M1`, `S1.M2`, …), verify the current code matches, fix drift on a single `chore/S1-verification-sweep` branch. **Acceptance:** every S1.M# has a matching commit or an explicit "already met" comment in the branch description.

---

## Section 2 — Authentication + JWT

**What it is:** admin + page-owner login, refresh tokens with rotation, admin-triggered page password reset with session invalidation.

- [x] **S2.M1** — 5-per-15-min login rate limit per IP (slowapi)
- [x] **S2.M2** — admin-triggered page password reset + `session_epoch` invalidation (pivoted away from email-based flow)
- [x] **S2.M3** — JWT refresh + rotation (`/api/auth/refresh`, `authedFetch` helper)
- [x] **S2.M4** — admin activity log UI (`/admin/activity-log`)

---

## Section 3 — Admin operations

**What it is:** bulk actions on pages/products, LLM stats dashboard, TTFV metric, onboarding tour, reusable empty-state component.

- [x] **S3.M1** — bulk actions on pages (delete / enable-LLM / disable-LLM)
- [x] **S3.M2** — bulk actions on products (delete / activate / deactivate via stock)
- [x] **S3.M4** — `/api/admin/llm/stats` endpoint (IntentCache + UnrecognizedQuery)
- [x] **S3.M5** — `/admin/llm-stats` frontend page with 30s auto-refresh
- [x] **S3.M6** — onboarding tour on page-owner Dashboard + TTFV metric at `/admin/ttfv`
- [x] **S3.M7** — reusable `EmptyState.jsx` component

---

## Section 4 — Meta / Facebook integration

**What it is:** reconnect flow, webhook subscription health, webhook signature enforcement, 24-hour messaging window, message-tag classifier for outside-window sends.

- [x] **S4.M1** — reconnect Meta flow (frontend action on already-connected pages)
- [x] **S4.M2** — webhook subscription health check
- [x] **S4.M3** — Meta webhook signature enforcement (401 on bad / missing signature)
- [x] **S4.M4** — 24-hour messaging window enforcement on `POST /api/page/messages`
- [~] **S4.M5** — Meta App Review submission prep (audit doc shipped; actual submission needs Meta account access + public URLs → user task)
- [x] **S4.M7** — message-tag classifier for outside-24h sends (`CONFIRMED_EVENT_UPDATE` / `POST_PURCHASE_UPDATE` / `ACCOUNT_UPDATE`)

---

## Section 5 — SKU catalog (retired)

**What it is:** the original 3-SKU model (ServerAccessTier / ProductPack / MessagePack). Auto-seed + price history existed for one phase, then the whole surface was replaced by BundlePack in section 6. Kept here only for historical clarity.

- [x] **S5.M1** — auto-seed 12 reference SKU rows (**superseded**, removed by S6.C1)
- [x] **S5.M2** — SKU price history table + admin view (**superseded**, removed by S6.C1)
- [x] **S5.M3** — admin SKU UI sort + active filter (**superseded**, removed by S6.C1)

---

## Section 6 — Billing + subscription (BundlePack model)

**What it is:** the commercial spine. Admin-managed 4-tier subscription (Trial / Starter / Growth / Pro). Merchants never buy directly — admin attaches a BundlePack to a page. Three-state lifecycle: ACTIVE → HALTED (messages=0) → GRACE (server expired, 15-day countdown) → hard delete. Full spec in Appendix F of `cuebee_master_project_plan.md`.

- [x] **S6.M1** — daily server-status sweep cron (**superseded** by S6.M14 lifecycle sweep, removed in S6.C1)
- [x] **S6.M3** — merchant top-up request flow (**superseded**, removed in S6.C2)
- [x] **S6.M5** — invoice PDF generation (reportlab, per-Purchase)
- [x] **S6.M6** — BundlePack + GlobalConfig models + admin CRUD + JSON-seeded 4 packages (`backend/config/subscription_packages.json`)
- [x] **S6.M10** — admin BundlePack assignment endpoint (`POST /api/admin/pages/{id}/subscription`) — applies Appendix F.4 reset atomically (server_paid_until, messages_remaining, product_slots_used, subscription_state); creates Purchase audit row (sku_type=`bundle_pack`); catalog preserved
- [x] **S6.M11** — auto-halt on messages=0 → `subscription_state="halted"` in `decrement_message`; messenger sends Bangla halt reply from `GlobalConfig.halt_message_bangla`
- [x] **S6.M14** — grace-period countdown cron: HALTED/ACTIVE → GRACE when `server_paid_until < now`; 15-day countdown from `server_paid_until`, not from messages=0
- [x] **S6.M15** — hard-delete cascade at end of grace (`hard_delete_repo.wipe_for_page`) — wipes PageAccount, Product, ProductUpload, Order+OrderItem, ConversationSession, failed_products, upload_jobs, job_trackers. Keeps Page row + BusinessProfile + Purchase + CostLog (audit)
- [x] **S6.M16** — no-LLM-without-subscription gate at `integrations/openai_client.py` via `subscription_context(page_id)` ContextVar. Raises `NoActiveSubscriptionError` if page is not `active`. Wired into messenger (via existing `_llm_gate_check`) + enrichment worker
- [ ] **S6.M17** — full admin subscription management UI. **Acceptance:** new page `/admin/subscriptions` listing every page with subscription_state chip + current BundlePack + messages_remaining + server_paid_until + grace_days_remaining. "Lifecycle sweep now" button (calls `sweepSubscriptionLifecycle()`). Cost-cap dashboard card (calls `fetchCostCapSnapshot()`). Sidebar link under admin "Operations" group. _(Assign modal + summary panel on `PageAccounts.jsx` already shipped in `chore/S6.C4`.)_
- [x] **S6.M18 backend** — merchant read-only endpoints (`GET /api/page/subscription`, `GET /api/page/bundle-packs`)
- [ ] **S6.M18 frontend** — merchant subscription page. **Acceptance:** new page `/page/subscription` shows current PageAccount snapshot (state chip, BundlePack name/code, messages remaining, server_paid_until, grace countdown), then a read-only "Available plans" list with a "contact admin to change plan" note. Sidebar link in page-owner "Manage" group. Uses existing `fetchMySubscription()` + `fetchAvailableBundlePacks()` helpers in `api.js`
- [x] **S6.C1** — dropped ServerAccessTier / ProductPack / MessagePack / SkuPriceHistory models + all their repos + `purchase_service.py` + `sku_price_history_service.py` + `PageAccount.server_tier_id` + `server_status` column + legacy Pydantic schemas + `/skus/price-history` endpoint. Legacy SKU sku_types (`server_access`/`product_pack`/`message_pack`) no longer accepted; only `bundle_pack` remains
- [x] **S6.C2** — merchant top-up request surface fully removed
- [x] **S6.C4** — BundlePack summary panel on `PageAccounts.jsx` + `AssignSubscriptionModal.jsx` component + all api.js helpers wired

---

## Section 7 — Product upload pipeline

**What it is:** the merchant catalog flow — draft → submit-for-review → admin approve → LLM enrichment → live product with embeddings. Async queue via ARQ, cost preview, batch resubmit, duplicate detection.

- [x] **S7.M1** — async enrichment queue via ARQ (Redis + arq-worker container)
- [x] **S7.M2** — duplicate product detection with merge dialog
- [x] **S7.M3** — batch resubmission for rejected uploads
- [x] **S7.M4** — cost pre-estimate + merchant confirm modal (Gate G4)
- [x] **S7.M5** — CSV async enrichment via ARQ

---

## Section 8 — Bot conversation flow (COD orders)

**What it is:** end-to-end customer message → intent classify → response, plus the COD order flow (bot sends payment methods + form template → customer replies with filled form → self-describing Order created → page-owner approves/rejects with Meta-window countdown).

- [x] **S8.M1** — idempotent order creation (unique `(page_id, psid, transaction_id)`)
- [x] **S8.M9** — COD payment prompt (Bangla, delivery charge as advance, strict 5-line form template)
- [x] **S8.M10** — payment-form reply parser → auto-create self-describing Order
- [x] **S8.M11** — approve/reject pending-order queue on page-owner panel (`/page/pending-orders`) with Meta-window countdown pill
- [x] **S8.M12** — approve/reject → end-customer Meta notification (Bangla, respects 24-h window)
- [x] **S8-CLEANUP (C1–C6)** — dropped CustomerProfile / Cart / CartItem / opt-in tracking / trust score / language lock-in / per-PSID rate limit / admin customers search

---

## Section 9 — Webhook infrastructure + cost control

**What it is:** the reliability layer under the webhook: dedup, async queue, circuit breaker, cost cap.

- [x] **S9.M1** — webhook dedup via Redis `SET NX EX` on Meta `message.mid`
- [x] **S9.M2** — ARQ queue in front of webhook (webhook handler enqueues, worker processes)
- [x] **S9.M3** — OpenAI circuit breaker (>2s timeout or 3 failures → 60s open → Bangla backoff reply)
- [x] **S9.M4** — daily USD cost-cap throttle (`DAILY_OPENAI_USD_CAP` env, default $10) — non-critical calls (enrichment, embeddings) blocked when cap hit; intent classify marked `critical=True` and always allowed. Admin snapshot at `GET /api/admin/pages/cost-cap`

---

## Section 14 — Infrastructure hardening

**What it is:** the ops layer before public launch.

- [ ] **S14.M7 — HTTPS config.** **Acceptance:** nginx reverse-proxy config + certbot renewal instructions written to `backend/docs/runbooks/https.md`. User deploys on their EC2 / ngrok setup; Claude only writes the config

---

## Final documentation

- [ ] **VersionTwo.md** — write `backend/docs/plan/VersionTwo.md` listing every v2 / deferred item (section 12 SRR, section 17 moat features, S15.M5 Loki, S15.M9 A/B testing, S15.M11 LangSmith, S10.M6 cross-encoder reranker, S13.M2–M4 Bangla fuzzy/translit search, S16.M13 Matryoshka embeddings, S16.M6 full soak test, S14.M5 Sentry, S14.M9 OWASP audit)
- [ ] **Delete `backend/docs/plan/cuebee_master_project_plan.md`** — the master plan retires once VersionOne.md + VersionTwo.md are the source of truth. Use `git rm` in a single `docs/retire-master-plan` chore branch
- [ ] **Delete `backend/docs/plan/v1-pending.md`** — this file supersedes it

---

## Environment / DB reset checklist (run before smoke-testing)

Every merged branch above that says **"requires DB reset"** was rolled into this list. When you next start the stack:

1. `docker compose down -v && docker compose up -d` (rebuilds every table from the current models + reseeds admin + reseeds BundlePacks from JSON)
2. arq-worker restart — covered by the `down -v && up -d` above
3. Assign a BundlePack to at least one test page via admin UI (`/admin/page-accounts` → pick page → "Assign Bundle Pack") — required for any LLM call to succeed on that page (S6.M16 gate)

---

## Deferred to v2 (do NOT touch for v1)

Full list will live in `VersionTwo.md`. Quick reference so you don't accidentally implement one of these while working v1:

- **Section 12** — three-source response router (SRR). Off-topic / small-talk / greeting orchestrator. Post-v1.
- **Section 17** — moat features: voice, image, fine-tuning, merchant analytics, WhatsApp, recommendation engine, churn prediction, proactive campaigns
- **S10.M6** — cross-encoder reranker (bge-reranker-base, 500 MB model)
- **S13.M2** — reply-language-matches-query-language (contradicts Bangla-only rule)
- **S13.M3–M4** — Bangla-script fuzzy + Banglish transliteration search
- **S14.M5** — Sentry integration
- **S14.M9** — OWASP Top-10 audit
- **S15.M5** — Loki self-hosted log aggregation (only past ~500 merchants)
- **S15.M9** — A/B testing infra for prompts
- **S15.M11** — LangSmith / Braintrust external eval
- **S16.M6** — 100 pages × 10 msg/sec full soak test
- **S16.M13** — Matryoshka embeddings (1536 → 512 dim optimization)
