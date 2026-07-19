#!/usr/bin/env python3
"""
Seed / sync the admin user in the database from the ADMIN_EMAIL and
ADMIN_PASSWORD values in .env. The backend also runs this automatically on
startup; this script is a manual convenience for the same operation.
"""

import os
from dotenv import load_dotenv
from app.database import engine, SessionLocal, Base
from app import models, auth

load_dotenv()

# Create tables if they don't exist
Base.metadata.create_all(bind=engine)


def init_admin_user():
    admin_email = os.getenv("ADMIN_EMAIL")
    admin_password = os.getenv("ADMIN_PASSWORD")

    if not admin_email or not admin_password:
        print("✗ ADMIN_EMAIL / ADMIN_PASSWORD are not set in .env")
        return

    db = SessionLocal()
    try:
        admin = db.query(models.Admin).filter(
            models.Admin.email == admin_email
        ).first()

        hashed_password = auth.hash_password(admin_password)

        if admin:
            admin.password = hashed_password
            action = "updated"
        else:
            admin = models.Admin(email=admin_email, password=hashed_password)
            db.add(admin)
            action = "created"

        db.commit()
        db.refresh(admin)

        print(f"✓ Admin user {action} from .env")
        print("\n" + "=" * 50)
        print("ADMIN CREDENTIALS (from .env)")
        print("=" * 50)
        print(f"Email:    {admin_email}")
        print(f"Password: {admin_password}")
        print("=" * 50)
        print("\nLogin:  POST /authorize/login")
        print('        {"email": "%s", "password": "<password>"}' % admin_email)
        print("Then send header: Authorization: Bearer <access_token>")

    except Exception as e:
        db.rollback()
        print(f"✗ Error seeding admin user: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    init_admin_user()
