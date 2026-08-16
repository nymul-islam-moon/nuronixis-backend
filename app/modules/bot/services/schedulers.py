"""Background maintenance loops owned by the bot subsystem.

Runs from FastAPI's startup event (main.py calls start_all). No extra
scheduler dependency — plain asyncio background tasks.
"""
import asyncio
from app.core.database import SessionLocal
from app.modules.bot.services import intent


CACHE_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
CART_CLEANUP_INTERVAL_SECONDS = 60 * 60  # 1 hour — more frequent for 12h expiry


async def _intent_cache_cleanup_loop():
    """Runs cleanup_intent_cache() once/day for the life of the app."""
    while True:
        db = SessionLocal()
        try:
            intent.cleanup_intent_cache(db)
        finally:
            db.close()
        await asyncio.sleep(CACHE_CLEANUP_INTERVAL_SECONDS)


async def _cart_cleanup_loop():
    """Runs cleanup_expired_carts() hourly to remove 12-hour-expired carts."""
    while True:
        db = SessionLocal()
        try:
            intent.cleanup_expired_carts(db)
        finally:
            db.close()
        await asyncio.sleep(CART_CLEANUP_INTERVAL_SECONDS)


def start_all():
    """Register every background loop with the current asyncio event loop.
    Called from FastAPI's on_event('startup')."""
    asyncio.create_task(_intent_cache_cleanup_loop())
    asyncio.create_task(_cart_cleanup_loop())


def seed_static_phrases():
    """Seed the static-phrase table if it isn't populated yet. Runs at
    process boot (before FastAPI accepts traffic)."""
    db = SessionLocal()
    try:
        intent.seed_static_phrases(db)
    finally:
        db.close()
