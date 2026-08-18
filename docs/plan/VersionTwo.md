# CueBee v2 — Deferred / Post-launch Roadmap

Everything explicitly cut from v1. Nothing here blocks the v1 launch. Each item has:
- **Why deferred** — the reason it didn't make v1
- **When to revisit** — the trigger to schedule it
- **Rough scope** — a size hint (S / M / L / XL)

**How to resume in a future session:**

> "Start v2 item `<name>` from `backend/docs/plan/VersionTwo.md`"

Claude will read the item, cut a git-flow feature branch, and ship it under the same ground rules as v1 (git-flow, single-line commits, no Claude co-author, DB reset on schema changes, arch_lint green).

**Legend:** `[ ]` not started · `[~]` in progress · `[x]` shipped

---

## Priority tiers

**Tier 1 — Ship first after v1 stabilises** (real-user data + revenue in hand)
- Section 12 SRR (three-source response router)
- S13.M3 / M4 (Bangla-script fuzzy + Banglish translit search)
- S14.M7 (HTTPS on real domain — see below)

**Tier 2 — Ship when scaling past ~50 merchants**
- S16.M6 (full soak test)
- S14.M5 (Sentry)
- S15.M9 (A/B prompt testing)
- S10.M6 (cross-encoder reranker)

**Tier 3 — Ship past ~500 merchants OR when specific pain proven**
- S15.M5 (Loki log aggregation)
- S15.M11 (LangSmith / Braintrust)
- S16.M13 (Matryoshka embeddings)
- S14.M9 (OWASP audit)

**Tier 4 — Moat features (biggest revenue upside, biggest effort)**
- Section 17 (voice / image / fine-tune / WhatsApp / analytics / recommendations / churn / broadcast)

---

## Section 12 — SRR (Three-Source Response Router)

**What it is:** an orchestrator that decides where the reply comes from for every incoming message. Three sources: (1) the merchant's product catalog, (2) the merchant's business info, (3) a global "unnecessary queries" cache for greetings / small-talk / off-topic. Per-page LLM-generated Bangla reply templates baked at page setup, so reply-time never writes freeform text.

**Why deferred:** v1 ships with a deterministic order-intent → COD form flow. Customers don't ask off-topic questions on a brand-new page yet — there's no traffic data to tune SRR against. Shipping it now optimises against imagined traffic.

**When to revisit:** after v1 has 30+ days of real conversation logs. When you see the same "how do I return this" / "when do you close" questions in `logs/messages.jsonl` more than a few times a day, SRR pays off.

**Scope:** XL — 13 milestones (SRR.M1 → SRR.M13) in the master plan. Includes template generator, cache warmer, per-page prompt-baking pipeline, and the orchestrator itself.

- [ ] **SRR.M1–M13** — see the deleted `cuebee_master_project_plan.md` section 12 for the full milestone breakdown (recover from git history when revisiting)

---

## Section 17 — Moat features

**What it is:** the "why can't a competitor copy this in 6 months" layer. High-effort, high-margin, all explicitly gated behind v1 stability.

**Why deferred:** every item here is a product bet, not a v1 requirement. They only make sense once you know which merchants are willing to pay more.

**When to revisit:** individually, driven by merchant demand. Don't build any of these speculatively.

- [ ] **S17.M1** — voice reply generation (Bangla TTS)
- [ ] **S17.M2** — image search on merchant catalog
- [ ] **S17.M3** — broadcast campaigns (opt-in tracking + Meta message tags)
- [ ] **S17.M4** — merchant analytics dashboard (conversion funnel, cost per order)
- [ ] **S17.M5** — WhatsApp channel (parallel to Messenger)
- [ ] **S17.M6** — fine-tuned per-merchant classifier (only if OpenAI intent accuracy drops)
- [ ] **S17.M7** — recommendation engine ("customers also bought")
- [ ] **S17.M8** — churn prediction on merchant subscriptions
- [ ] **S17.M9** — proactive re-engagement campaigns (customer went silent)
- [ ] **S17.M10** — multi-page merchant analytics rollup
- [ ] **S17.M11** — public API for merchant integrations
- [ ] **S17.M12** — competitor price monitoring
- [ ] **S17.M13** — supplier / inventory sync
- [ ] **S17.M14** — merchant leaderboards + gamification

---

## Search + retrieval improvements

### S10.M6 — Cross-encoder reranker (bge-reranker-base)

**What it is:** a second-stage reranker that runs after the pgvector top-K query. Uses a ~500 MB local model to re-score the top 20 → 5 with a fine-tuned relevance signal. Adds 50–100 ms per query.

**Why deferred:** v1 search is 4 layers + embeddings + adaptive multi-vector. No evidence this is the bottleneck yet.

**When to revisit:** only if the S10 search-eval harness (S11.M6) shows semantic gaps on real merchant catalogs.

**Scope:** M — one branch, needs model download + container config.

- [ ] **S10.M6** — cross-encoder rerank stage after pgvector top-K

### S13.M2 — Reply-language-matches-query-language

**What it is:** would reply in whatever language the customer wrote in (Bangla → Bangla, English → English, Banglish → Banglish).

**Why deferred:** contradicts the section 1 non-negotiable "Bangla-only replies". Kept in this doc only so future you doesn't accidentally spec it again.

**When to revisit:** if the business rule changes. Product decision, not tech decision.

- [ ] **S13.M2** — **do not implement without changing section 1 first**

### S13.M3 / S13.M4 — Bangla-script fuzzy + Banglish transliteration search

**What it is:** rescue mis-typed queries — Bangla with wrong spellings ("বাশমতী" → "বাসমতি"), and Banglish transliteration ("bashmoti chaal" → matches "basmati rice").

**Why deferred:** embeddings already handle a lot of this. Real search logs will show whether it's a real gap or an imagined one.

**When to revisit:** after 2 weeks of production traffic. If you see "search returned nothing" for queries that clearly had a match, ship this.

**Scope:** M — needs a Bangla ICU library + a Banglish translit table.

- [ ] **S13.M3** — Bangla-script fuzzy matching
- [ ] **S13.M4** — Banglish transliteration search

---

## Ops + observability

### S14.M5 — Sentry integration

**What it is:** external error tracking. Every unhandled exception gets grouped, deduped, alerted.

**Why deferred:** v1 ships with structlog + `logs/system.log` + the `system_log` DB table. Enough signal for 10–100 merchants.

**When to revisit:** when you have paying customers whose bugs you're missing because they never open a support ticket. Usually somewhere past 50 merchants.

**Scope:** S — one branch, mostly config + a `sentry_sdk.init()` call.

- [ ] **S14.M5** — Sentry SDK + release tracking

### S14.M7 — HTTPS on real domain (nginx + certbot)

**What it is:** move off ngrok. Real domain, real Let's Encrypt cert on your EC2 instance, nginx reverse-proxy fronting FastAPI.

**Why deferred:** v1 runs on ngrok, which provides a valid HTTPS URL out of the box (Meta accepts it as a webhook endpoint). No production TLS work needed until you're ready to leave ngrok.

**When to revisit:** the day you buy the `cuebee.com`-equivalent domain and provision a real EC2 instance.

**Scope:** S — Claude writes `backend/docs/runbooks/https.md` (nginx config + certbot commands). User deploys.

- [ ] **S14.M7** — nginx + certbot runbook

### S14.M9 — OWASP Top-10 audit

**What it is:** structured security review against the OWASP Top-10 (injection, broken auth, XSS, IDOR, etc.). Includes a pen-test pass.

**Why deferred:** the current surface is admin + page-owner login only, both behind JWT + rate-limited. Not public-facing. Doing it now would find issues nobody can currently exploit.

**When to revisit:** before the first non-invite-only launch to public merchants.

**Scope:** L — an external firm typically runs the audit; internally you fix findings.

- [ ] **S14.M9** — OWASP Top-10 audit + remediation

### S15.M5 — Loki self-hosted log aggregation

**What it is:** ship all container logs to a central Loki instance, query with Grafana.

**Why deferred:** the plan says "optional, only past ~500 merchants". Local file logs + `docker logs` scale fine below that.

**When to revisit:** when `docker logs` on one host stops being enough (multi-host deploy).

**Scope:** M — Loki + Promtail + Grafana docker-compose stack.

- [ ] **S15.M5** — Loki log aggregation

### S15.M9 — A/B testing infrastructure for prompts

**What it is:** run two versions of the classifier prompt in parallel, compare accuracy, gradually shift traffic.

**Why deferred:** v1 has one prompt per stage. Nothing to A/B yet. The S11.M6 eval harness gives you enough signal for one-off prompt tuning.

**When to revisit:** when you have a real prompt-tuning hypothesis you want to test at scale (e.g. "shorter prompt = better accuracy on colloquial Bangla").

**Scope:** M — bucket assignment per PSID, cost split, reporting dashboard.

- [ ] **S15.M9** — A/B prompt testing infra

### S15.M11 — LangSmith / Braintrust external evaluation

**What it is:** ship prompt evaluation to an external SaaS (LangSmith or Braintrust) that has a much richer UI + auto-scoring than the home-grown S11.M6 harness.

**Why deferred:** S11.M6 is sufficient until it isn't. External tools add per-request cost + one more vendor to manage.

**When to revisit:** when the home-grown harness stops giving you the diagnostic granularity you need.

**Scope:** M — SDK integration + eval dataset export.

- [ ] **S15.M11** — LangSmith / Braintrust eval

---

## Performance + scale

### S16.M6 — 100 pages × 10 msg/sec full soak test

**What it is:** synthetic-load test — 100 concurrent merchant pages, each with 10 customer messages/sec, sustained for hours. Catches connection-pool leaks, memory bloat, queue backpressure.

**Why deferred:** the plan says "before crossing 100 merchants in prod". v1 is 10–100 merchants; a light smoke test (10 pages × 1 msg/sec) is enough.

**When to revisit:** as you approach 50 merchants in prod.

**Scope:** L — Locust or k6 harness + synthetic Meta webhook generator + observability during the test.

- [ ] **S16.M6** — 100×10 soak test

### S16.M13 — Matryoshka embeddings (1536 → 512 dim)

**What it is:** truncate the 1536-dim embeddings to 512 dims using Matryoshka Representation Learning, reducing index size and query latency ~3×.

**Why deferred:** v1 isn't at a scale where embedding latency matters. Recall may drop; not worth risking accuracy for speed we don't need.

**When to revisit:** only if S16.M3 (async embedding batching) + S16.M10 (query audit) show embedding latency as an actual bottleneck, AND a recall benchmark shows <3% drop.

**Scope:** M — re-index every product; new HNSW config; recall regression test.

- [ ] **S16.M13** — Matryoshka 512-dim embeddings

---

## Ground rules (same as v1)

- git-flow: feature branch off `develop`, merged with `--no-ff`
- single-line commit messages (`type(scope): summary`)
- no Claude author or co-author on any commit
- never touch Docker — user runs the stack
- any DB schema change = full DB reset
- arch_lint must stay `OK — 0 violations`
- no `§` symbol — write "section 12"
- backend + frontend are separate git repos
