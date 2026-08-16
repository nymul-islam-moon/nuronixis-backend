"""Admin LLM stats — aggregates cache hit rates so admin can see how much
work the caches are actually saving (S3.M4).

Cross-module read: goes through a bot-service pass-through to keep
`modules/admin/*` from importing `modules/bot/repositories/*` directly
(module-boundary rule 2). The pass-through is added below.
"""
from __future__ import annotations

from sqlalchemy.orm import Session


def get_stats(db: Session) -> dict:
    # Local import to sidestep any boot-time cycle risk with core.auth →
    # admin/router → this service → bot services → …
    from app.modules.bot.services import intent as bot_intent
    return bot_intent.get_cache_stats(db)
