# Nuronixis Backend

FastAPI-based backend for the Nuronixis product management system. Handles product uploads, enrichment via LLM, embeddings, admin approvals, and intelligent search.

## Prerequisites

- Docker & Docker Compose
- Python 3.11+ (for local development, optional with Docker)
- PostgreSQL 15+ (provided by Docker)
- OpenAI API key (in `.env` file)

## Quick Start with Docker

### 1. Start the Backend

```bash
cd /Projects/Python/nuronixis/nuronixis-backend
docker compose up -d
```

This starts:
- **Backend API** on `http://localhost:8000`
- **ARQ Worker** (`arq-worker`) — background jobs: Meta webhook processing, product enrichment, the stale-processing reaper (every 15 min), order cleanup, and the nightly lifecycle sweep. No exposed port; check it with `docker ps` / `docker compose logs arq-worker`.
- **PostgreSQL Database** on `127.0.0.1:55432` (host-only)
- **pgAdmin** (optional) on `http://localhost:5050`

### 2. Verify Backend is Running

```bash
curl http://localhost:8000/docs
```

You should see the Swagger UI with all API endpoints documented.

### 3. View Docker Logs

**View all service logs:**
```bash
docker compose logs -f
```

**View only backend logs:**
```bash
docker compose logs -f backend
```

**View only database logs:**
```bash
docker compose logs -f postgres
```

**View only ARQ worker logs (background jobs: webhook processing, enrichment, cleanup sweeps):**
```bash
docker compose logs -f arq-worker
```

**View last 100 lines:**
```bash
docker compose logs --tail 100 backend
```

**Search for errors in logs:**
```bash
docker compose logs backend | grep ERROR
```

**Follow logs in real-time with timestamps:**
```bash
docker compose logs -f --timestamps backend
```

### 4. Stop the Backend

```bash
docker compose down
```

## File Structure

This backend follows **Clean Architecture + Repository Pattern**, organized by feature module. Each module owns its `routers/` (API layer), `services/` (business logic), and `repositories/` (data access).

```
nuronixis-backend/
├── .env                          # Environment variables (DO NOT commit)
├── alembic/                      # Database migrations
├── app/
│   ├── main.py                   # FastAPI app initialization
│   ├── models.py                 # Shared SQLAlchemy ORM models
│   ├── schemas.py                # Shared Pydantic schemas
│   ├── schemas_admin.py          # Admin-specific schemas
│   ├── constants.py
│   ├── worker_settings.py        # ARQ background worker config
│   │
│   ├── bootstrap/                # Startup wiring: admin seed, jobs, postgres
│   ├── core/                     # Cross-cutting: auth, cache, database, settings,
│   │                             #   api_response wrapper, logger, rate limiting,
│   │                             #   circuit breaker, exception handlers
│   ├── integrations/             # External services: OpenAI, Meta Graph API,
│   │                             #   ARQ queue, Redis-backed caches/rate limiter
│   ├── shared/                   # Cross-module utilities: order codes, token
│   │                             #   estimator, LLM cost tracker
│   │
│   └── modules/                  # Feature modules (routers + services + repositories)
│       ├── admin/                # Admin auth, dashboard stats, TTFV
│       ├── auth/                 # Login/token issuance
│       ├── billing/              # Subscriptions, purchases, invoices, page accounts
│       ├── bot/                  # Meta webhook, conversation logging, intent detection
│       ├── catalog/              # Product upload, enrichment, adaptive search, job tracking
│       ├── customers/            # Orders, inventory, customer checkout info
│       └── pages/                # Page (tenant) & business profile management
│
├── config/                       # bot_messages.json, product_attribute_schemas.json
├── docs/                         # Architecture notes, plans, reports, runbooks
├── scripts/                      # arch_lint.py and other maintenance scripts
├── sql/                          # One-off SQL migrations
├── nginx/                        # Reverse proxy config
└── requirements.txt              # Python dependencies
```

## Key Endpoints

### Page Owner (Authenticated with `page_token`)

**Products:**
- `POST /api/page/uploads` — Create product draft
- `PATCH /api/page/uploads/{upload_id}` — Edit draft
- `POST /api/page/uploads/{upload_id}/submit-for-review` — Submit for admin review
- `POST /api/page/uploads/bulk-submit` — Bulk submit for review
- `GET /api/page/uploads` — List all your uploads
- `DELETE /api/page/uploads/{upload_id}` — Delete draft/rejected product

**Job Tracking (Real-time SSE):**
- `GET /api/page/jobs/{job_id}/stream` — Stream bulk submission progress

### Admin (Authenticated with `admin_token`)

**Product Reviews:**
- `GET /api/admin/product-uploads/pending` — List pending submissions with token estimates
- `GET /api/admin/product-uploads/{upload_id}` — View product for review
- `POST /api/admin/product-uploads/{upload_id}/approve` — Approve & trigger enrichment
- `POST /api/admin/product-uploads/{upload_id}/reject` — Reject with feedback
- `POST /api/admin/product-uploads/bulk-approve` — Bulk approve products

**Job Tracking (Real-time SSE):**
- `GET /api/admin/jobs/{job_id}/stream` — Stream bulk approval progress

### Search (Public or Authenticated)

- `GET /api/products/search` — Search across all live products
- `GET /api/products/by-page/{page_id}` — List products by page

## Authentication

Two token types:

**Admin Token** (`admin_token`):
- Generated at `/api/admin/login` (email + password)
- Grants access to admin endpoints
- Stored in `localStorage` as `admin_token`

**Page Owner Token** (`page_token`):
- Generated at `/api/page/login` (page name + password)
- Grants access to page-specific uploads & products
- Stored in `localStorage` as `page_token`

## Environment Variables (.env)

Required variables:

```
# OpenAI
OPEN_AI_API_KEY=sk-...your-key...

# Database
DATABASE_URL=postgresql://postgres:<db-password>@nuronixis-postgres:5432/nuronixisdb
POSTGRES_PASSWORD=<db-password>   # same value as in DATABASE_URL; read by docker-compose

# JWT
SECRET_KEY=your-very-secret-random-key-minimum-32-characters...
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=1440

# Admin Account (seeded on startup)
ADMIN_EMAIL=admin@example.com
ADMIN_PASSWORD=<strong-admin-password>
ADMIN_NAME="Admin Name"

# Meta Webhook
META_APP_ID=...
META_APP_SECRET=...
META_PAGE_ACCESS_TOKEN=...
META_WEBHOOK_VERIFY_TOKEN=...   # verifies Meta's webhook subscription handshake
```

⚠️ **WARNING:** Never edit `.env` via git. It contains secrets. Changes must be made locally only.

Optional variables:

```
# Days to keep customer message text (webhook_events + conversation context). Default 7.
MESSAGE_RETENTION_DAYS=7

# Fernet key encrypting pages.meta_page_access_token / meta_app_secret at rest.
# Without it, Meta credentials are stored as plain text (a warning is logged).
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
META_CREDENTIALS_KEY=
```

## Product Upload Workflow

### Phase 1: Draft (Page Owner)
1. Page owner uploads product CSV or manually enters product data
2. System validates immediately (product_name, price, etc.)
3. Product saved as **draft** with validation errors shown
4. Page owner edits draft until valid ✓

### Phase 2: Submission (Page Owner)
1. Page owner clicks "Submit for Review" button
2. Status changes: `draft` → `submitted_for_review`
3. Sent to admin queue

### Phase 3: Review (Admin)
1. Admin views pending submissions with estimated tokens & costs
2. Admin opens product details (status → `under_review`)
3. Admin reviews product data

### Phase 4: Approval (Admin)
1. Admin clicks **Approve** button
2. System:
   - Marks as `approved`
   - Normalizes product data via LLM (add synonyms, use cases, keywords)
   - Generates 3 embeddings (identity, semantic, full)
   - Inserts product into `products` table
   - Activates LLM for page (if first product)
   - Logs all costs to `cost_logs` table
3. Product status changes: `approved` → `enriching` → `live`
4. Product now searchable via `/api/products/search`

### Phase 5: Rejection (Admin)
1. Admin clicks **Reject** button + enters feedback
2. Status changes: `under_review` → `rejected`
3. Page owner can:
   - Edit the product
   - Resubmit for another review cycle

## Cost Tracking

All LLM and embedding operations are logged:

- **LLM Normalization** (gpt-4o-mini): $0.15/1M input + $0.60/1M output tokens
- **Embeddings** (text-embedding-3-small): $0.02/1M tokens

Costs stored per product in `cost_logs` table. Admin can view costs; page owners cannot.

## Bulk Operations

### Bulk Submit (Page Owner)
- Submit multiple draft products at once
- Returns `job_id` for real-time progress tracking
- Uses SSE at `/api/page/jobs/{job_id}/stream`
- Shows progress % and individual product status

### Bulk Approve (Admin)
- Approve multiple products at once
- Intelligently batches to avoid token limit errors (stays under 120k GPT limit)
- Returns `job_id` for real-time progress tracking
- Uses SSE at `/api/admin/jobs/{job_id}/stream`
- Enriches products sequentially with adaptive batching

## Development

### Local Setup (without Docker)

```bash
# Install dependencies
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt

# Run backend
uvicorn app.main:app --reload

# Backend runs on http://localhost:8000
```

### Database

PostgreSQL schema is auto-created on first startup via SQLAlchemy `create_all()`.

**To fully reset the backend (containers + data):**

```bash
docker compose -f /Projects/Python/nuronixis/nuronixis-backend/docker-compose.yml down -v
docker compose -f /Projects/Python/nuronixis/nuronixis-backend/docker-compose.yml up -d
```

The `-v` flag also removes the `nuronixis_postgres_data` and `nuronixis_redis_data` volumes, so Postgres re-initializes empty and the schema auto-creates again on startup.

⚠️ This deletes ALL data (every subscription/order/product row). Use only for development/testing.

## Troubleshooting

### Backend not responding?

```bash
# Check if container is running
docker ps

# Check logs for errors
docker compose logs backend | tail -50

# Restart container
docker compose restart nuronixis-backend
```

### Database connection error?

```bash
# Check if PostgreSQL container is running
docker compose logs nuronixis-postgres | tail -20

# Verify DATABASE_URL in .env is correct
# Format: postgresql://postgres:<db-password>@nuronixis-postgres:5432/nuronixisdb
```

### OpenAI API key error?

```bash
# Verify OPEN_AI_API_KEY is set in .env
grep OPEN_AI_API_KEY /Projects/Python/nuronixis/nuronixis-backend/.env

# If missing, add your key to .env and restart
docker compose restart nuronixis-backend
```

### Background jobs not running? (webhook replies, enrichment, cleanup sweeps stuck)

```bash
# Check if the worker container is up (not restarting)
docker ps

# Check its logs for a startup crash
docker compose logs arq-worker | tail -50

# Restart it
docker compose restart arq-worker
```

### Module not found error?

```bash
# Rebuild the Docker image
docker compose build --no-cache nuronixis-backend

# Then restart
docker compose up -d
```

## API Documentation

Once running, visit:

- **Swagger UI:** http://localhost:8000/docs
- **ReDoc:** http://localhost:8000/redoc
- **OpenAPI JSON:** http://localhost:8000/openapi.json

All endpoints are documented with request/response examples.

## Git Workflow

This backend uses **git-flow**:

- Work on `feature/*` branches off `develop`
- Push to remote: `git push origin feature/your-branch`
- Create pull request to `develop` (with `--no-ff` merge)
- `main` is production only

## Questions?

Check `.env` configuration, Docker logs, and API documentation above. For detailed architectural decisions, see `CLAUDE.md` in the project root.
