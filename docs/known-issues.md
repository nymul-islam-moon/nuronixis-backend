# Known issues

Confirmed, unresolved problems in the backend, found by reading the code on 2026-12-03. Each entry names where it
is and what it affects. Remove an entry only in the PR that fixes it, after checking the fix.

Severity: **High** (security or data risk), **Medium** (wrong behaviour or misleading operation), **Low**
(cleanup, stale text).

## Confirmed

### K1. Insecure fallback for `SECRET_KEY` — High
- Where: `app/core/auth.py` (`os.getenv("SECRET_KEY", "<placeholder>")`) and the same default in
  `app/core/settings.py`.
- Impact: if `SECRET_KEY` is missing from the environment, the API starts and signs JWTs with a key that is public in
  the repository, so anyone could forge admin tokens. It should refuse to start instead.

### K2. Weak fallback for `POSTGRES_PASSWORD` — Medium
- Where: `docker-compose.yml` (`POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-…}`).
- Impact: without the variable the database uses a default password that is in the repository. Postgres is bound to
  `127.0.0.1`, which limits the exposure.

### K3. Demo sign-ins kept in source and served without login — Medium
- Where: `app/modules/site/services/meta_review_service.py` (`REVIEW_LOGINS`), served by
  `GET /api/site/meta-review` (public, rate limited, hidden from the API docs).
- Impact: a working manager login and a working shop login are readable by anyone who knows the URL and by anyone
  with repository access. Intended for Meta's app review; the accounts must hold no real data and their passwords
  should come from the environment or be rotated after each review.

### K4. Every invalid or expired JWT is logged at ERROR with a token prefix — Low
- Where: `app/core/auth.py` `verify_token`.
- Impact: routine expired sessions become grouped errors in the System Monitor, and the log line includes the first
  20 characters of the token and the secret's length. It should be a warning without token data.

### K5. `POST /api/log/frontend` does not use the response envelope — Low
- Where: `app/main.py` `log_frontend` returns `{"ok": true}`.
- Impact: breaks the "every endpoint returns `ok()`" rule; harmless for the frontend, which ignores the body.

### K6. Code comments point to documentation that no longer exists — Low
- Where: `app/main.py` (`docs/runbooks/arch-lint.md`; "see CLAUDE.md for the drop-and-recreate procedure", which
  CLAUDE.md never had), `scripts/arch_lint.py` (`docs/runbooks/arch-lint.md`), `app/core/list_cache.py`
  (`docs/plan/server-side-lists.md`), `app/core/settings.py` (`docs/reports/…`, `docs/plan`),
  `app/modules/bot/services/messenger/formatting.py` (`docs/MESSENGER_SEARCH_INTEGRATION.md`).
- Impact: misleading pointers. The content now lives in `docs/architecture.md`, `docs/api.md` and
  `docs/deployment.md`; the comments should be updated in the next code change that touches those files.

### K7. `secret_box` names a script that does not exist — Low
- Where: `app/core/secret_box.py` docstring mentions `python -m app.scripts.encrypt_meta_credentials`.
- Impact: there is no `app/scripts/`; plain credentials are encrypted automatically at startup
  (`app/bootstrap/credentials.py`).

### K8. Leftover files from earlier setups — Low
- `check_db.py` imports `app.database` (does not exist) and inserts a hard-coded local path; it cannot run.
- `alembic/` and `alembic.ini` are configured but `alembic/versions/` is empty and nothing runs Alembic.
- `sql/` holds old one-off SQL scripts that nothing runs.
- `CUSTOMER_EMAIL`, `CUSTOMER_PASSWORD`, `CUSTOMER_NAME`, `CUSTOMER_PHONE` are declared in `app/core/settings.py` but
  not used anywhere in `app/`.
- Impact: confusion for new developers; candidates for removal.

## Unverified concerns

Not confirmed as bugs; worth a look.

- `--forwarded-allow-ips=*` trusts `X-Forwarded-For` from any sender. Safe only while the API port stays bound to
  `127.0.0.1` behind nginx (`docker-compose.yml`, `Dockerfile`).
- `tests/test_admin_lists_queries.py` gives a different query count on a database that already holds data; on an
  empty database (as in CI) it passes.
