# v1 Launch — Pending Checklist

Everything here is what's LEFT to ship for v1. Everything already done lives in `cuebee_master_project_plan.md` section 0 (progress ledger). When you want to resume, tell Claude:

> "Continue the v1 batch from `backend/docs/plan/v1-pending.md`"

Claude will read this file, pick the next unchecked item, cut a git-flow feature branch, ship it, merge, and move on until the list is empty. Then it writes `VersionOne.md` + `VersionTwo.md` and deletes the master plan file.

Order matters — top to bottom. Each item is a git-flow feature branch off `develop`, merged with `--no-ff`, single-line commit message, no Claude co-author.

---

## Backend

- [ ] **S1.M1 – S1.M7 verification sweep** — read each S1 milestone in `cuebee_master_project_plan.md`, verify current code matches, fix any drift on a single `chore/S1-verification-sweep` branch.

---

## Frontend

- [ ] **S6.M17 — full admin subscription management UI**
  - New page `/admin/subscriptions` — table of every page with subscription_state chip, current BundlePack, messages remaining, server_paid_until, grace_days_remaining
  - "Lifecycle sweep now" button → calls `sweepSubscriptionLifecycle()`
  - Cost-cap dashboard card → calls `fetchCostCapSnapshot()` (today's USD, cap, throttled?)
  - Sidebar link under admin "Operations" group
  - _(Assign modal + summary panel on PageAccounts already shipped in `chore/S6.C4`.)_

- [ ] **S6.M18 — merchant subscription page (frontend)**
  - New page `/page/subscription` — read-only view of current PageAccount (state chip, BundlePack name/code, messages remaining, server_paid_until, grace countdown)
  - Section below: "Available plans" — list of active BundlePacks (read-only, "contact admin to change plan" note)
  - Bangla halt / grace banner reused from GlobalConfig template
  - Sidebar link in page-owner "Manage" group
  - API helpers `fetchMySubscription` + `fetchAvailableBundlePacks` already exist in `api.js`

---

## Ops / infra

- [ ] **S14.M7 — HTTPS config**
  - Write nginx reverse-proxy config + certbot renewal instructions under `backend/docs/runbooks/https.md`
  - You deploy on your EC2 / ngrok setup; Claude only writes the config

---

## Docs (LAST — do after every item above is merged and smoke-tested)

- [ ] **VersionOne.md** at `backend/docs/plan/VersionOne.md`
  - Everything shipped for v1: bullet list of every S# milestone + feature branch name

- [ ] **VersionTwo.md** at `backend/docs/plan/VersionTwo.md`
  - Everything deferred: SRR (section 12), section 17 moat features (voice/image/finetune/analytics/WhatsApp/recommendations/churn), S15.M5 Loki, S15.M9 A/B testing, S15.M11 LangSmith, S10.M6 cross-encoder reranker, S13.M2–M4 Bangla fuzzy/translit search, S16.M13 Matryoshka embeddings, S16.M6 full soak test, S14.M5 Sentry, S14.M9 OWASP audit

- [ ] **Delete `backend/docs/plan/cuebee_master_project_plan.md`** (git rm)

---

## Ground rules for the batch (reminder)

- git-flow: feature branch off `develop`, merged with `--no-ff`
- one-line commit messages (`type(scope): summary`)
- no Claude co-author on any commit
- never touch Docker — user runs the stack
- every DB schema change = full DB reset (user runs `docker compose down -v && docker compose up -d`)
- arch_lint must stay `OK — 0 violations` after every commit
- backend + frontend are separate git repos; cut each chore branch off its own `develop`
