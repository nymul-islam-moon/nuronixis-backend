# CLAUDE.md — backend

Rules that apply to any work inside this `backend/` directory.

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
- Group commits by section/concern, not by file or by chronology.
- Never force-push. Never rewrite published history without explicit permission.

## Docs and reports

- Every `.html` file created inside this backend (including anything under `docs/`, `logs/`, or ad-hoc reports) **must use a dark theme by default** — dark background, light text, muted borders. No prefers-color-scheme toggle needed; just default-dark. This keeps generated reports consistent with how the user reviews them.

## Runtime data

- `logs/messages.jsonl` — the conversation log — is gitignored. Never commit it; it grows unbounded and contains PSIDs and message content.
