# Testing

## 1. What runs in CI

`.github/workflows/ci.yml`, on every pull request and on pushes to `develop` / `production`:

| Job | Commands |
|---|---|
| `checks` | `pip install ruff==0.17.6` · `ruff check app scripts` · `python scripts/arch_lint.py` · `python -m compileall -q app scripts` |
| `tests` | `pip install -r requirements.txt -r requirements-dev.txt` · `python -m pytest tests -q -p no:warnings` |

The `tests` job starts Postgres (`pgvector/pgvector:0.8.7-pg16`, DB `nuronixisdb`), `redis` on 6379 and `redis-chat`
on 6380, and sets `DATABASE_URL`, `REDIS_URL`, `CHAT_REDIS_URL`, `SECRET_KEY`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`,
`META_APP_SECRET` and `NX_FAIL_ON_SKIP=1` (test-only values in the workflow file). A PR must be green before merge.

## 2. Running locally

You need Python 3.12, Postgres 16 with the `vector` extension, and Redis. Then:

```bash
pip install -r requirements.txt -r requirements-dev.txt
export DATABASE_URL=postgresql://<user>:<password>@localhost:<port>/<test db>
export REDIS_URL=redis://localhost:<port>/0 CHAT_REDIS_URL=redis://localhost:<port>/0
export SECRET_KEY=<any 32+ chars> ADMIN_EMAIL=admin@test.local ADMIN_PASSWORD=<any>
python scripts/arch_lint.py
python -m pytest tests -q -p no:warnings
python -m pytest tests/test_ai_credentials.py -q        # one file
```

- Use an empty database for the test run. A few tests count SQL queries or rows
  (`tests/test_admin_lists_queries.py`) and give wrong results on a database that already holds data.
- Without Postgres or Redis many tests **skip** themselves (handy on a laptop). In CI a skip is a failure
  (`NX_FAIL_ON_SKIP=1`, `tests/conftest.py`).
- Tests that store AI keys need `META_CREDENTIALS_KEY` set to a Fernet key for that shell only. Never put test
  values into `.env`.

## 3. Structure and conventions

- One flat folder `tests/`, files named `test_<feature>.py`; pytest 9 (`requirements-dev.txt`).
- `tests/conftest.py`: fails skipped tests in CI, clears Redis rate-limit keys (`LIMITS:*`) before the run, and
  lowers bcrypt cost so creating users is fast.
- API tests build the real app (`from app import main`) and call it with `fastapi.testclient.TestClient`, creating
  the rows they need and cleaning them up; DB tests are marked with a `skipif` on database availability.
- Pure logic is tested by calling services directly with small fakes. Tests that reach OpenAI, Meta or Google code
  patch those calls (`unittest.mock` / `monkeypatch`); a test must never call a real external service.

## 4. Guard tests (they protect project rules)

| Test | Fails when |
|---|---|
| `test_list_endpoints_guard.py` | A list endpoint declares its own `offset`/`limit` or skips `ListParams` / `paginated()` |
| `test_list_query.py`, `test_list_cache.py` | The shared paging, search, sort or list cache behave differently |
| `test_code_quality.py` | Any undefined name in `app/` |
| `test_references_exist.py` | Code calls a function or sets a column that no longer exists |
| `test_policy_matches_system.py` | The built-in Privacy Policy / Terms text no longer matches what the system does |
| `test_admin_lists_queries.py` | Admin lists run a query per Page (N+1) |

`scripts/arch_lint.py` is the static guard for the module rules (see [architecture.md](architecture.md#4-layering-and-module-rules));
`python scripts/arch_lint.py --list` prints every violation and warning without failing.

## 5. Adding tests

- Every bug fix and every new endpoint gets a test in the matching `tests/test_<feature>.py`.
- A new list endpoint needs a test for paging, search and an unknown sort field (422).
- Keep tests independent: create your own Page/admin rows with unique names and remove them at the end.
- When a change alters what the Privacy Policy describes, update the legal text and its test together.

## 6. Sample data (not read by tests or code)

- `docs/test/products.csv`, `docs/test/questions_answers.csv`: sample product list and question/answer pairs for manual checks of the bot.
- `docs/test_data/`: product files of different sizes for upload and bot checks (`grocery_products_10.csv`, `grocery_products_500.csv`, `products.csv`, `products20 - Sheet1.csv`), and token-length test files (`tea_low_token_test.csv`, `tea_large_token_test.csv`).

No test or application code reads these files. Use them by hand through the upload screens. Add a new sample file here when you add one.
