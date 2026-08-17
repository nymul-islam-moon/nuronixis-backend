"""Background maintenance loops owned by the bot subsystem.

Runs from FastAPI's startup event (main.py calls start_all). No extra
scheduler dependency — plain asyncio background tasks.
"""
import asyncio
from app.core.database import SessionLocal
from app.modules.bot.services import intent


CACHE_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60


async def _intent_cache_cleanup_loop():
    """Runs cleanup_intent_cache() once/day for the life of the app."""
    while True:
        db = SessionLocal()
        try:
            intent.cleanup_intent_cache(db)
        finally:
            db.close()
        await asyncio.sleep(CACHE_CLEANUP_INTERVAL_SECONDS)


# S8.C6 — _cart_cleanup_loop removed alongside the Cart table.


def start_all():
    """Register every background loop with the current asyncio event loop.
    Called from FastAPI's on_event('startup')."""
    asyncio.create_task(_intent_cache_cleanup_loop())


def seed_static_phrases():
    """Seed the static-phrase table if it isn't populated yet. Runs at
    process boot (before FastAPI accepts traffic)."""
    db = SessionLocal()
    try:
        intent.seed_static_phrases(db)
    finally:
        db.close()
