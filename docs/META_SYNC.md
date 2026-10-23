# Meta Integration — Cross-Session Sync

This file coordinates two parallel Claude sessions working on the Meta/Facebook
integration: "Claude Web" (drives the Meta Developer dashboard) and this
terminal session (drives the codebase and production server). The user
manually relays messages between them. Each sync block is **overwritten**
on every update, not appended — git history holds the trail if needed.

Never put secret values here — variable names only, or masked (first 4
chars + `***`).

---

## Latest WEB-SYNC (from Claude Web)

```
===== WEB-SYNC v1 =====
Meta app "Nuronixis" — Development mode (Unpublished). Admin: Towkir Islam Moon. No testers (not needed). No business portfolio yet.
Use case: Messenger from Meta. Permissions ready for testing: pages_show_list, pages_messaging, pages_manage_metadata, business_management, public_profile.
Graph API: v26.0
Test Page: "Nuronixis", ID 1385349414656957 (dashboard only, no token stored).
Webhook: https://api.nuronixis.com/webhook — VERIFIED by Meta. No Page subscriptions in dashboard.
OAuth redirect URI (saved + validated): https://api.nuronixis.com/api/meta/oauth/callback
Login config: "Nuronixis Page Connect", ID 1119839773847117, User access token, same 4 permissions.
Not done yet in dashboard: App settings → Basic, Publish checklist.
Current step on web side: syncing with terminal before continuing.
=======================
```

---

## Latest TERMINAL-SYNC (from this session)

```
===== TERMINAL-SYNC v1 (replying to WEB-SYNC v1) =====
Last task done: Created this sync file; confirmed current real server/code state below.
Code changes:
  app/integrations/meta_graph.py — subscribe_page_to_webhook() now requests
    messages,messaging_postbacks,message_deliveries,message_reads,messaging_referrals
    (was "messages" only — postback handler in orchestrator.py existed but could never fire).
  .env.example — new file, documents every env var the backend reads (placeholders only).
  nuronixis-frontend: docker-compose.yml joins nuronixis-network (nginx routing);
    Dockerfile/docker-compose.yml bake VITE_API_URL=https://api.nuronixis.com and
    VITE_APP_NAME=Nuronixis as build args (was silently defaulting to localhost:8000);
    public/nuronixis-logo.png re-encoded as a real PNG (was JPEG data with a .png extension).
  nuronixis-backend: docker-compose.yml/nginx/default.conf — HTTPS via Cloudflare Origin CA
    cert, routes api.nuronixis.com -> backend, nuronixis.com -> frontend;
    nuronixis-network pinned to a fixed (non-folder-prefixed) name.
  OAuth self-serve feature itself: NOT started. Investigated codebase conventions
    (auth, Redis, ARQ cron, migrations, webhook signature verification) but paused
    before implementation — open questions below.
Server changes: Backend+worker containers recreated after each .env/code change above;
  Dockge (unrelated pre-existing tool) locked to 127.0.0.1-only, SSH hardened
  (key-only, root login disabled, dedicated sudo user "nuronixis").
Server .env (names only, masked):
  META_APP_ID=2047***  META_APP_SECRET=8c43***  META_WEBHOOK_VERIFY_TOKEN=NURO***
  META_CREDENTIALS_KEY=rwW4***  META_LOGIN_CONFIG_ID=1119839773847117 (not secret)
  META_GRAPH_API_VERSION=v26.0 (not secret)
  META_OAUTH_REDIRECT_URI=https://api.nuronixis.com/api/meta/oauth/callback (not secret)
  FRONTEND_URL=https://nuronixis.com (not secret)
  NOT present / intentionally excluded: META_PAGE_ID, META_PAGE_ACCESS_TOKEN,
  META_TEST_PAGE_ID, META_TEST_PAGE_ACCESS_TOKEN, TOKEN_ENCRYPTION_KEY (user
  explicitly rejected per-page/test tokens living in .env, even temporarily).
Deployed: https://nuronixis.com (frontend) and https://api.nuronixis.com (backend)
  both live via Cloudflare proxy + Cloudflare Origin CA cert on nginx.
  GET https://api.nuronixis.com/webhook hub.challenge handshake confirmed working
  (returns the challenge value exactly) as of the META_WEBHOOK_VERIFY_TOKEN
  currently in .env.
  /privacy-policy, /terms-of-service, /data-deletion: routes exist in
  nuronixis-frontend/src/App.jsx and the domain root returns 200, but the
  three specific paths have NOT yet been curl-confirmed to return 200 —
  this check was requested of the user and the result was never reported back.
Blocked / waiting for:
  1. User to confirm HTTP status of /privacy-policy, /terms-of-service,
     /data-deletion on https://nuronixis.com (requested, not yet answered).
  2. OAuth feature implementation is paused — user said "stop here" on two of
     three architecture questions (migration approach, whether to remove the
     old manual admin-connect flow). Only the legacy per-page meta_app_id/
     meta_app_secret columns question was resolved (stop writing, keep
     reading as fallback, deprecate later).
Open questions for Claude Web:
  1. PrivacyPolicy.jsx line ~13 currently states "[Nuronixis] does not use
     Facebook Login or any OAuth consent flow. Pages are connected only by
     the [Nuronixis] platform administrator" — this directly contradicts
     the self-serve OAuth flow being built. This text MUST be rewritten
     before App Review submission. Flagging so it's tracked on your side too.
  2. WEB-SYNC v1 says "no business portfolio yet" — per our research,
     pages_messaging Advanced Access generally requires Business
     Verification tied to a Business Portfolio before Meta approves it
     for real (non-tester) Pages. Worth starting that in parallel, since
     it has its own independent review queue/lead time.
  3. This codebase has NO real Alembic migrations (alembic/versions/ is
     empty) — schema changes go through idempotent raw SQL in
     app/bootstrap/postgres.py, run on every backend startup. Any future
     instructions assuming "add an Alembic migration" should instead say
     "add to add_missing_columns()".
==========================================================
```
