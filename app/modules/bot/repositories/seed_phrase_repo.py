"""Repository for SeedPhrase (Table 1) — the static hardcoded fuzzy-match
table used by intent Stage -1 (pg_trgm similarity). Seeded once at startup
by the intent service and read on every classify_intent() call."""
from __future__ import annotations

from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def find_best_fuzzy_match(
    db: Session, normalized: str, threshold: float
) -> Optional[tuple[models.SeedPhrase, float]]:
    """Return the top pg_trgm match above `threshold`, or None."""
    similarity = func.similarity(models.SeedPhrase.phrase, normalized)
    row = (
        db.query(models.SeedPhrase, similarity.label("sim"))
        .filter(similarity > threshold)
        .order_by(similarity.desc())
        .first()
    )
    if row is None:
        return None
    seed, sim = row
    return seed, sim


def get_by_phrase(db: Session, phrase: str) -> Optional[models.SeedPhrase]:
    return (
        db.query(models.SeedPhrase)
        .filter(models.SeedPhrase.phrase == phrase)
        .first()
    )


def count(db: Session) -> int:
    return db.query(models.SeedPhrase).count()


def add(db: Session, seed: models.SeedPhrase) -> None:
    db.add(seed)
