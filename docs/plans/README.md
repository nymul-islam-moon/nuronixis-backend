# Plans

Plans for major features or changes, written **before** implementation. One file per plan:
`docs/plans/YYYY-MM-DD-<short-name>.md`. Small fixes need no plan; an issue is enough.

## Rules

- Only a plan with status **Accepted** is approved for implementation. An agent never starts work on a plan that is
  Not Decided, In Review or Rejected.
- The plan is updated in the PR that implements it (status → **Completed**, plus anything that changed on the way).
- If a plan changes another repository (for example a response shape the frontend reads), link the matching plan in
  `nuronixis-frontend/docs/plans/`.
- Do not write speculative plans; write one when there is a real problem to solve.

## Statuses

| Status | Meaning |
|---|---|
| Not Decided | Drafted; nobody has reviewed it |
| In Review | Being discussed; may change |
| Accepted | Approved for implementation |
| Rejected | Not doing it (keep the file and say why) |
| Completed | Implemented and merged |

## Template

Copy this into a new file:

```markdown
# <Plan title>

- Status: Not Decided
- Date: YYYY-MM-DD
- Issue: <link>
- Related plan (frontend): <link or "none">

## Problem
What is wrong or missing today, with evidence (file paths, logs, user reports).

## Goals
- ...

## Non-goals
- ...

## Proposed approach
How it will work. Name the modules, services and repositories that change.

## Affected modules
- `app/modules/<module>/...`

## API impact
New or changed endpoints, request and response shapes, whether the frontend must change first or after.

## Database impact
New tables or columns, the `add_missing_columns()` statements, backfills, anything destructive.

## Security considerations
Auth, roles, page scoping, secrets, customer data.

## Testing strategy
Which tests are added or changed; what is checked by hand.

## Risks
What could go wrong and how we would notice.

## Acceptance criteria
- [ ] ...

## Status notes
Decisions and changes made during review or implementation.
```

## Current plans

None yet. Older plans were removed when the docs were rewritten on 2026-12-03; what they decided is recorded in
[`../decisions.md`](../decisions.md).

## Removed plan files

- `docs/ai-bot-plan.html` ("Full-AI Bot Plan", an HTML design page) was removed on 2026-12-04. Nothing referenced it. It is in git history at commit `8fe80a4`.
