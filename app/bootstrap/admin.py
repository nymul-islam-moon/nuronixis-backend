"""Admin sync from .env — the single always-sync (not seed-once) step.

Overwrites the single admin row's email + password from .env on EVERY startup
so editing .env + restarting always takes effect — including changing
ADMIN_EMAIL itself. Single-operator system: lookup by 'first row', not by
email match.
"""
from __future__ import annotations

import os

from sqlalchemy.orm import Session

from app import models
from app.core import auth
import logging

logger = logging.getLogger(__name__)


def sync_admin_from_env(db: Session) -> None:
    admin_email = os.getenv("ADMIN_EMAIL")
    admin_password = os.getenv("ADMIN_PASSWORD")
    admin_name = os.getenv("ADMIN_NAME")

    if not admin_email or not admin_password:
        logger.info("[bootstrap.admin] ADMIN_EMAIL/ADMIN_PASSWORD not set — skipping admin sync")
        return

    # Only the super admin is synced from .env; manager accounts are never touched here.
    existing = (db.query(models.Admin).filter(models.Admin.role == "super_admin")
                .order_by(models.Admin.created_at).first())
    if existing:
        existing.email = admin_email
        existing.password = auth.hash_password(admin_password)
        if admin_name:
            existing.full_name = admin_name
        db.commit()
        logger.info(f"[bootstrap.admin] admin updated from .env — email={admin_email}")
    else:
        db.add(models.Admin(
            email=admin_email,
            password=auth.hash_password(admin_password),
            full_name=admin_name,
            role="super_admin",
        ))
        db.commit()
        logger.info(f"[bootstrap.admin] admin created from .env — email={admin_email}")
