# CLAUDE.md — backend

Rules that apply to any work inside this `backend/` directory.

## 🔴 CRITICAL: NEVER RUN DOCKER YOURSELF

**This is NON-NEGOTIABLE.**

### The Rule:
- ❌ **NEVER** run `docker compose up`, `docker compose down`, `docker build`, etc.
- ❌ **NEVER** start or stop containers
- ❌ **NEVER** restart services
- User runs Docker manually in a separate terminal
- Assistant only verifies status with `docker ps`, `curl`, or similar read-only commands

### Why:
- User has their own Docker setup running in another terminal
- Running containers yourself breaks the user's environment
- Can cause data loss or port conflicts
- User needs full control over Docker lifecycle

### What To Do Instead:

**If you need to check if backend is running:**
```bash
curl http://localhost:8000/docs  # Check if backend responds
curl http://localhost:3001       # Check if frontend responds
docker ps                         # List running containers (read-only)
```

**If backend/frontend is NOT running:**
- ✅ Tell the user: "Backend is not responding, please start it in your terminal"
- ✅ Wait for user to manually start
- ❌ DO NOT start it yourself

**After fixing code:**
- ✅ Say: "Ready to test - start your servers when ready"
- ✅ Tell user what to test
- ❌ DO NOT run anything

### Examples of What NOT To Do:
```bash
❌ docker compose up -d
❌ docker compose down
❌ docker compose restart
❌ docker ps -q | xargs docker stop
❌ Any docker command that modifies containers
```

### Examples of What IS OK:
```bash
✅ docker ps (read-only, lists containers)
✅ curl http://localhost:8000/docs (check if running)
✅ docker logs container_name (read-only logs)
```

---

## `.env` — absolutely do not touch

**Never write, edit, delete, move, rename, `chmod`, or perform any git operation on `backend/.env`.**

Reading is fine (`cat`, `grep`, `os.getenv`). Everything else is forbidden — no exceptions without explicit, in-the-moment user confirmation. This includes:

- Editing, appending, rewriting, or overwriting `.env`
- Deleting it (`rm`, `git rm`, `git rm --cached`) — the `--cached` variant looks harmless but a subsequent merge removes the file from disk (this is exactly what happened on 2026-07-25)
- Any change to `.gitignore` that would start or stop tracking `.env`, including flipping any `!.env` un-ignore rule
- Committing it, staging it, resetting/checking-out a ref whose tree differs at `.env` (back up first and warn the user)

**Why:** `.env` holds admin credentials, Meta app secret, page access token, OpenAI/Azure keys, admin email/password, and customer seed data. Losing or leaking any of these is expensive to recover.

**If a task appears to need `.env` modified:** stop, describe what you'd do and why, and get explicit yes/no from the user before touching the file. Do not act on an inferred permission from an earlier message.

## Git

- The git repo is scoped to this `backend/` directory. There is no repo at the project root and there should not be one — nothing outside `backend/` belongs in this repo.
- Follow **git-flow**: work on `feature/*` branches off `develop`, merge back into `develop` with `--no-ff`. `main` is production and is not touched unless explicitly asked.
- Never commit to `main` or `develop` directly.
- Group commits by section/concern, not by file or by chronology.
- Never force-push. Never rewrite published history without explicit permission.
- **NEVER add Claude / Anthropic as author or co-author on any commit.**
  - No `Co-Authored-By: Claude ...` trailer, no `--author="Claude ..."`.
  - Every commit is authored solely by the user. Applies to feat / fix /
    chore / docs / refactor / test — no exceptions, no matter how many
    tools the assistant used to produce the change.
- **Single-line commit messages only.**
  - Use `git commit -m "type(scope): short summary"` with one line.
  - No HEREDOC bodies, no bullet lists, no multi-paragraph explanations.
  - Details belong in the PR description or the plan doc, not the commit.

## Code Standards

- Follow Clean Architecture + Repository Pattern
- Use ApiResponse wrapper for all endpoints
- No raw dicts/lists, always wrap responses
- Add validation at system boundaries only
- Don't add error handling for impossible scenarios

## Lists and tables

Every list that can grow is paged, searched and sorted on the server. A new list endpoint takes
`params: ListParams = Depends(list_params)` and returns `paginated(...)` (`app/core/list_query.py`); never your own
`offset`/`limit`, never "return all rows". Counts for tabs and cards come from the server too. Page 1 of a default
view may use `core/list_cache.py` (see `docs/plan/server-side-lists.md`). `tests/test_list_endpoints_guard.py` enforces it.

## Docs and reports

- Every `.html` file created inside this backend (including anything under `docs/`, `logs/`, or ad-hoc reports) **must use a dark theme by default** — dark background, light text, muted borders. No prefers-color-scheme toggle needed; just default-dark. This keeps generated reports consistent with how the user reviews them.

## Runtime data

- `logs/messages.jsonl` — the conversation log — is gitignored. Never commit it; it grows unbounded and contains PSIDs and message content.
