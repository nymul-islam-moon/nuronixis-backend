# Architecture lint runbook

The architecture lint (`backend/scripts/arch_lint.py`) enforces the four
module-boundary rules from `docs/cuebee_master_project_plan.md` section 2.5.
It runs on every commit via pre-commit and blocks the merge if any rule is
violated.

## What it checks

| # | Rule | Grep-based check |
|---|------|------------------|
| 1 | Repositories own SQL | No `db.query()` / `session.query()` outside `app/modules/*/repositories/` or `app/bootstrap.py` |
| 2 | No cross-module repo reads | No `from app.modules.<other>.repositories` inside `app/modules/<self>/`; go through the other module's `services.*` |
| 3 | SDKs live in integrations | No `openai` / `facebook_business` imports outside `app/integrations/` |
| 4 | main.py is wiring only | `app/main.py` may import `core.*`, `shared.*`, `integrations.*`, `bootstrap`, `modules.*.routers`, and `modules.bot.services.schedulers` — nothing else |

## Run it manually

```bash
cd backend
python3 scripts/arch_lint.py            # exits 1 on any violation
python3 scripts/arch_lint.py --list     # prints violations but exits 0
```

Output on a clean tree:

```
arch_lint: OK — 0 violations
```

Output on a broken tree — one line per violation, grouped by rule.

## When it fires in pre-commit

If any Python file in `app/` was modified in the staged changes, the hook
runs `arch_lint.py` and blocks the commit if the exit code is non-zero. Fix
the reported files, `git add` them, and commit again. Never bypass the hook
with `--no-verify` — that undoes the safety net.

## Adding a new intentional exception

There are no exceptions today. If a legitimate need arises:

1. Prefer refactoring the code to comply. That's almost always right.
2. If the code genuinely can't comply (e.g. a startup migration needs
   `db.query` outside a repository), extend the check to allowlist the
   specific file — do NOT weaken the rule broadly.

## Adding a fifth check

Follow the existing pattern in `arch_lint.py`:

1. Write a `check_<name>(path: Path) -> list[str]` function.
2. Add it to the `CHECKS` tuple.
3. Update this runbook and section 2.5 of the master plan.
4. Fix any pre-existing violations the new check surfaces in the same
   milestone branch — don't merge a lint tool that fails on the current
   tree.

## CI wiring

S0.M4 wires only pre-commit. CI wiring lands with S16.M9 (CI setup). Until
then the pre-commit hook is the sole enforcement point.
