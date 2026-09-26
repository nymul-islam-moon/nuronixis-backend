# Meta platform-policy compliance audit — 2026-08-16

**Scope:** Nuronixis's Facebook Messenger integration.
**Auditor:** platform team.
**Deliverable of:** S4.M5 (Meta App Review submission prep).

---

## 1. Permissions requested

| Permission | Used for | Approval type |
|---|---|---|
| `pages_messaging` | Receiving customer messages via webhook + sending bot replies + admin/page-owner manual sends via `POST /api/page/messages`. | App Review required. |
| `pages_show_list` | Admin registers a page and Meta returns the merchant's owned pages so admin can pick the right one to connect. | App Review required. |
| `business_management` | Long-lived page access tokens for pages owned by a Business Manager. | App Review required. |
| `pages_manage_metadata` | (Only if we later need to programmatically manage the page's webhook subscription state per-page. Not yet required — currently done at connect time via `subscribe_page_to_webhook`.) | Deferred until needed. |

---

## 2. Compliance checklist (Meta Messenger Platform)

| Requirement | Status | Where enforced |
|---|---|---|
| HTTPS on webhook URL | ✅ (via nginx reverse proxy in prod) | `docs/runbooks/` — S14.M7 pending. |
| Verify `X-Hub-Signature-256` on every POST | ✅ | `app/modules/bot/routers/webhook.py` (S4.M3); bad/missing signature → 401. |
| Respect 24-hour messaging window for freeform text | ✅ | `POST /api/page/messages` blocks outside-window sends (S4.M4). |
| Only send with valid message tag outside 24 h | ⏸ pending | S4.M7 — message-tag classifier. |
| Per-(page, PSID) opt-in / opt-out record | ⏸ pending | S4.M6 — opt-in tracking. |
| Data-deletion callback endpoint | ⏸ pending | Standard Meta requirement; will land with S4.M5 submission prep. |
| Data-deletion instructions URL (public) | ⏸ pending | Publish under `docs/policies/` before submission. |
| Privacy policy URL (public) | ⏸ pending | Same. |
| Rate-limit + backoff on Send API | ✅ (httpx defaults + Meta's own throttle response handling) | `integrations/meta_graph.send_text_from_page`. |
| Log every inbound webhook (for audit) | ✅ | `models.WebhookEvent` + `webhook_event_repo.list_paginated` (surfaced in `/admin/webhook/events`). |
| Log every outbound send (for audit) | ✅ | `cost_logs` + `system_log`. |
| Store credentials at rest, never expose to LLM | ✅ | Meta credentials live only in the `pages` table columns; never included in any prompt (audited via arch_lint rule 3 — no direct Meta SDK use outside `integrations/`). |
| Ability to revoke a page's connection | ✅ | `POST /api/admin/pages/{id}/reset-password` invalidates every session (S2.M2 pivoted). Delete-page cascades cleanly (S3.M1). |

---

## 3. Data-deletion callback (to add before submission)

Meta requires a `deauthorize_callback_url` and `data_deletion_url` on the app.
Skeleton to implement:

- `POST /api/meta/deauthorize` — receives Meta's deauthorization ping; verify
  signature, look up the page by `page_id`, flip `is_meta_connected=False`,
  null out credentials, keep customer/order data.
- `GET /api/meta/data-deletion-status?id=<confirmation_code>` — returns the
  status of an earlier deletion request. Meta polls this.
- `POST /api/meta/data-deletion` — receives a deletion request for a specific
  user; enqueue a job that removes PSID-linked customer profile + conversation
  sessions across every page they've messaged. Return a confirmation URL.

None of these are shipped yet; they land as a follow-up feature branch
`feature/meta-data-deletion-callbacks` before submission.

---

## 4. Submission-package artefacts

For the App Review submission, prepare these (mostly manual admin work):

- Screencast (≤3 min per permission): admin login → connect Meta → real
  customer message → bot reply → order flow. One clip per permission.
- Text walkthrough with role credentials (test admin + test page owner) so
  Meta reviewers can reproduce.
- Privacy policy URL (public).
- Terms of service URL (public).
- Data-deletion instructions URL (public).
- Business verification (if requesting `business_management`).

---

## 5. Sign-off

Item | Owner | Date
--- | --- | ---
Data-deletion endpoints implemented | backend | pending
Privacy + TOS URLs published | ops | pending
Screencasts recorded | ops | pending
Business verification submitted | ops | pending
App Review submission filed | ops | pending

Merging this audit doc records the audit itself. The remaining sign-off
items are outside the scope of automated coding — they need real Meta
account access + external URLs. S4.M5 is therefore considered
**partial-shipped** (audit doc + gap list only); reopen when the manual
steps land to close it.
