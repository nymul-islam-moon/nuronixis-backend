"""N68 — DB access for the IP block list, allowlist, security log and settings."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def get_blocked(db: Session, ip: str) -> Optional[models.SecurityBlockedIp]:
    return db.query(models.SecurityBlockedIp).filter(models.SecurityBlockedIp.ip == ip).first()


def list_blocked(db: Session) -> list[models.SecurityBlockedIp]:
    return db.query(models.SecurityBlockedIp).order_by(models.SecurityBlockedIp.blocked_at.desc()).all()


def blocked_ips(db: Session) -> list[str]:
    return [r[0] for r in db.query(models.SecurityBlockedIp.ip).all()]


def save(db: Session, row) -> None:
    db.add(row)
    db.commit()


def delete(db: Session, row) -> None:
    db.delete(row)
    db.commit()


def get_allowed(db: Session, ip: str) -> Optional[models.SecurityAllowedIp]:
    return db.query(models.SecurityAllowedIp).filter(models.SecurityAllowedIp.ip == ip).first()


def list_allowed(db: Session) -> list[models.SecurityAllowedIp]:
    return db.query(models.SecurityAllowedIp).order_by(models.SecurityAllowedIp.created_at.desc()).all()


def allowed_ips(db: Session) -> list[str]:
    return [r[0] for r in db.query(models.SecurityAllowedIp.ip).all()]


def add_event(db: Session, **fields) -> None:
    db.add(models.SecurityEvent(**fields))
    db.commit()


def list_events(db: Session, limit: int, kind: str | None = None, ip: str | None = None) -> list[models.SecurityEvent]:
    q = db.query(models.SecurityEvent)
    if kind:
        q = q.filter(models.SecurityEvent.kind == kind)
    if ip:
        q = q.filter(models.SecurityEvent.ip == ip)
    return q.order_by(models.SecurityEvent.at.desc()).limit(limit).all()


def count_events_since(db: Session, kind: str, since: datetime) -> int:
    return (db.query(models.SecurityEvent)
            .filter(models.SecurityEvent.kind == kind, models.SecurityEvent.at >= since).count())


def prune_events(db: Session, before: datetime) -> int:
    n = db.query(models.SecurityEvent).filter(models.SecurityEvent.at < before).delete()
    db.commit()
    return n


def get_config(db: Session, key: str) -> Optional[str]:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    return row.value if row else None


def set_config(db: Session, key: str, value: str, description: str) -> None:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    if row is None:
        row = models.GlobalConfig(key=key, value=value, description=description)
        db.add(row)
    else:
        row.value = value
    db.commit()
