# CueBeeTest Backend

Complete FastAPI backend with PostgreSQL database, authentication, and Meta Graph API integration.

## Quick Start

### 1. Run ngrok (expose to public)
```bash
ngrok http 80
```
Public URL: `https://proton-corsage-agreement.ngrok-free.dev`

### 2. Run all services (backend, nginx, postgres)
```bash
cd backend
docker compose up -d
```

This automatically starts:
- ✅ Backend (port 8000)
- ✅ Nginx reverse proxy (port 80)
- ✅ PostgreSQL database (port 5432)

Startup is idempotent — on every boot the backend will:
- create the pgvector + pg_trgm extensions
- create any missing tables (via SQLAlchemy `create_all`)
- create the HNSW + trigram + GIN indexes
- sync the admin row from `ADMIN_EMAIL` / `ADMIN_PASSWORD` in `.env`
- create the test customer from `CUSTOMER_EMAIL` / `CUSTOMER_PASSWORD` in `.env` if missing
- seed `scripts/fixtures/test_products.csv` **only if** the test customer was just created this boot (never overwrites live catalogs)

### 3. Fresh database (wipe + reseed)

```bash
docker compose down -v && docker compose up -d
```

That's the whole reset flow — no separate script. `down -v` drops the Postgres volume, `up -d` boots the backend which rebuilds schema + reseeds admin + test customer + fixture products.

To fill the adaptive pipeline columns (`normalization_tier`, `vec_identity`, `vec_semantic`, `vec_full`) on the seeded products, call:

```bash
curl -X POST http://localhost/admin/adaptive/reprocess \
  -H "Authorization: Bearer <admin_token>" \
  -H "Content-Type: application/json" \
  -d '{"include_unprocessed": true, "limit": 100}'
```

## Database Schema

### Admin Table
```
id (primary key)
email (unique)
password (hashed)
created_at
```

### Customer Table
```
id (primary key)
email (unique)
password (hashed)
name
phone (optional)
company_name
business_type
created_at
```

### Page Table
```
id (primary key)
customer_id (foreign key)
page_name
META_APP_ID
META_APP_SECRET
META_PAGE_ID
META_PAGE_ACCESS_TOKEN
META_WEBHOOK_VERIFY_TOKEN
created_at
```

## API Endpoints

### ADMIN ENDPOINTS (/authorize/ prefix)

#### 1. Admin Login
```
POST /authorize/login
```
Request:
```json
{
  "email": "admin@example.com",
  "password": "password123"
}
```
Response:
```json
{
  "access_token": "eyJhbGc...",
  "token_type": "bearer"
}
```

#### 2. List Customers
```
GET /authorize/customers
Headers: Authorization: Bearer {token}
```
Returns all customers with contact info plus a summary of each linked Facebook page.

#### 3. Get Customer
```
GET /authorize/customers/{customer_id}
Headers: Authorization: Bearer {token}
```
Returns one customer with full details, including all stored Meta page columns.

#### 4. Register Customer
```
POST /authorize/customers
Headers: Authorization: Bearer {token}
```
Request (the Facebook page fields are optional — include them to connect the customer's page; constant values like the redirect/webhook URL stay in `.env`):
```json
{
  "email": "customer@example.com",
  "password": "password123",
  "name": "John Doe",
  "phone": "+8801711000000",
  "company_name": "Acme Inc",
  "business_type": "E-commerce",
  "page_name": "Acme FB Page",
  "META_APP_ID": "...",
  "META_APP_SECRET": "...",
  "META_PAGE_ID": "...",
  "META_PAGE_ACCESS_TOKEN": "...",
  "META_WEBHOOK_VERIFY_TOKEN": "..."
}
```

#### 5. Delete Customer
```
DELETE /authorize/customers/{customer_id}
Headers: Authorization: Bearer {token}
```
Deletes the customer and their linked Facebook page(s).

#### 6. Verify Meta API
```
GET /authorize/verify-meta
Headers: Authorization: Bearer {token}
```
Returns Meta page info if credentials valid.

### CUSTOMER ENDPOINTS (/api/ prefix)

#### 1. Customer Login
```
POST /api/login
```
Request:
```json
{
  "email": "customer@example.com",
  "password": "password123"
}
```

#### 2. Dashboard
```
GET /api/dashboard
Headers: Authorization: Bearer {token}
```
Returns customer info + all Meta pages data.

### UTILITY ENDPOINTS

#### Health Check
```
GET /health
```
Response: `{"status":"ok"}`

## Test with curl

### Admin Login
```bash
curl -X POST http://localhost/authorize/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@example.com","password":"password123"}'
```

### Customer Login
```bash
curl -X POST http://localhost/api/login \
  -H "Content-Type: application/json" \
  -d '{"email":"customer@example.com","password":"password123"}'
```

### Get Dashboard
```bash
curl -X GET http://localhost/api/dashboard \
  -H "Authorization: Bearer YOUR_TOKEN"
```

## Environment Variables

See `.env` file:
- `SECRET_KEY` - JWT secret key
- `ALGORITHM` - JWT algorithm (HS256)
- `ACCESS_TOKEN_EXPIRE_MINUTES` - Token expiry time
- `DATABASE_URL` - PostgreSQL connection string
- `META_*` - Meta API credentials
- `NGROK_URL` - Ngrok tunnel URL
- `ADMIN_EMAIL` - Admin login email (seeded/synced into the admins table on startup)
- `ADMIN_PASSWORD` - Admin login password (seeded/synced into the admins table on startup)

## Architecture

- **Framework:** FastAPI + Uvicorn
- **Database:** PostgreSQL (Docker)
- **Auth:** JWT + Bcrypt
- **Reverse Proxy:** Nginx
- **Containers:** 3 (backend, nginx, postgres)
- **Network:** cuebee-network (all services connected)

## Common Docker Commands

Run from `backend/` unless otherwise noted.

### Start / rebuild

```bash
# first run or after pulling code (no image rebuild)
docker compose up -d

# after changing Python code, Dockerfile, or requirements.txt — forces rebuild
docker compose up --build -d
```

### Stop

```bash
# stop containers, keep volumes (database preserved)
docker compose down

# stop containers AND delete all volumes — WIPES the database
# use when you want a fresh Postgres + reseed from .env
docker compose -f /Projects/Python/CueBeeTest/backend/docker-compose.yml down -v
```

The absolute-path form of the wipe command is safe to run from any working directory.

### View logs

```bash
# follow one container by its container_name from docker-compose.yml
docker logs -f cuebee-backend        # FastAPI app
docker logs -f cuebee-nginx          # reverse proxy
docker logs -f cuebee-postgres       # database

# equivalent via docker compose (must be run from backend/)
docker compose logs -f backend
docker compose logs -f postgres
docker compose logs -f nginx
```

Container names are declared in `docker-compose.yml` (`cuebee-backend`, `cuebee-nginx`, `cuebee-postgres`).
