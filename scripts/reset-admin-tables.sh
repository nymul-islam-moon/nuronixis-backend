#!/usr/bin/env bash
# Drops the admin-family tables (admins + everything that FKs to admins.id) so
# they get recreated on the next backend startup with the current model schema.
#
# USE ONLY after changing the schema of one of these tables in models.py.
# Customer / page / product / order data is NOT touched.
#
# Run from anywhere:
#   bash backend/scripts/reset-admin-tables.sh

set -euo pipefail

echo "[reset-admin-tables] Dropping admin_actions, payments, llm_subscriptions, plans, admins..."
docker exec cuebee-postgres psql -U postgres -d cuebedb -c "
  DROP TABLE IF EXISTS admin_actions CASCADE;
  DROP TABLE IF EXISTS payments CASCADE;
  DROP TABLE IF EXISTS llm_subscriptions CASCADE;
  DROP TABLE IF EXISTS plans CASCADE;
  DROP TABLE IF EXISTS admins CASCADE;
"

echo "[reset-admin-tables] Restarting backend so create_all() rebuilds them..."
docker compose -f backend/docker-compose.yml restart backend

echo "[reset-admin-tables] Done. Admin will be re-seeded from .env on startup."
