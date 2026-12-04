# AGENTS.md — nuronixis-backend

Instructions for any AI agent working in this repository. Project knowledge lives in [`docs/`](docs/); this file
only says how to use it and which rules are never broken.

## Before you change anything

1. Read [`docs/architecture.md`](docs/architecture.md) before any significant change.
2. Read the docs for the area you touch: [`api.md`](docs/api.md), [`security.md`](docs/security.md),
   [`testing.md`](docs/testing.md), [`deployment.md`](docs/deployment.md), [`observability.md`](docs/observability.md).
3. Check [`docs/known-issues.md`](docs/known-issues.md) and [`docs/plans/`](docs/plans/README.md). Only plans with
   status **Accepted** are approved for implementation.
4. Follow the conventions you find in the code and in `docs/`. Never invent behaviour the code does not have.

## While you work

- Update the affected docs **in the same PR** as the code (API change → `api.md`, module change →
  `architecture.md`, auth change → `security.md`, test or CI change → `testing.md`, Docker or release change →
  `deployment.md`, logging change → `observability.md`). Do not touch unrelated docs.
- Record significant technical decisions in [`docs/decisions.md`](docs/decisions.md).
- Remove an entry from `known-issues.md` only after verifying the fix.
- Never write secrets (keys, tokens, passwords, customer data) into code, docs, logs or commits.
- The frontend lives in `nymul-islam-moon/nuronixis-frontend`; its `docs/api-usage.md` lists which screens call
  which endpoints. A response-shape change here needs a matching frontend change.

## Hard rules

- **Never run Docker** that changes state (`docker compose up/down/restart/build`, starting or stopping
  containers). Read-only checks are fine: `docker ps`, `docker logs <name>`, `curl http://localhost:8000/health`.
  If the backend is not running, ask the user to start it.
- **Never touch `.env`**: no edit, delete, move, rename, chmod, `git add`, `git rm` (also not `--cached`), and no
  `.gitignore` change that would track it. Reading is fine. If a task needs `.env` changed, stop and ask.
- **Git**: git-flow. Branch `feature/*` (or `bugfix/*`) off `develop`; PRs target `develop`; `production` is
  released only through a `develop → production` PR. Never commit to `develop` or `production` directly, never
  force-push, never rewrite published history.
- **Protected branches**: `develop` and `production` have a GitHub ruleset. Direct pushes are refused; changes go through a PR with the `checks` and `tests` checks passing. Never try to bypass it.
- **Commits**: one line, `type(scope): summary`. No body. No Claude/Anthropic author or `Co-Authored-By` trailer.
- **Code**: Clean Architecture + Repository pattern; every endpoint returns `ok(...)` or `paginated(...)`
  (`app/core/api_response.py`); validate at system boundaries only; no error handling for impossible cases.
  `scripts/arch_lint.py` enforces the module rules.
- **Lists**: every list that can grow takes `params: ListParams = Depends(list_params)` and returns
  `paginated(...)` (`app/core/list_query.py`). Never your own `offset`/`limit`, never "return all rows".
  `tests/test_list_endpoints_guard.py` enforces it.
- **HTML reports** created in this repo use a dark theme by default.
- **Runtime data** under `logs/` and `media/` is never committed.
