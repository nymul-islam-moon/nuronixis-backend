"""Console → System → Schedulers — /api/admin/schedulers/* (super admin only)."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.integrations.arq_queue import get_arq_pool
from app.modules.ops.services import scheduler_service as svc

router = APIRouter(prefix="/api/admin/schedulers", tags=["admin:schedulers"])
_ADMIN = auth.get_current_admin


class JobUpdate(BaseModel):
    daily_time: Optional[str] = None        # HH:MM, Bangladesh time
    options: Optional[dict] = None


@router.get("")
def list_jobs(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Every schedule: the jobs (kind daily: you set the time; kind auto: fixed system timing), `redis`, every
    timer kept in Redis with live counts, and `retention`, other data deleted by itself after a time limit."""
    items = svc.list_jobs(db)
    return ok({"items": items, "count": len(items), "redis": svc.redis_timers(), "retention": svc.retention()},
              "Scheduled jobs retrieved.")


@router.put("/{key}")
async def update_job(key: str, body: JobUpdate, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    out = svc.update(db, key, body.daily_time, body.options)
    if key == svc.ORDER_EXPORT and body.daily_time is not None:
        await svc.ensure_scheduled(await get_arq_pool())          # the new time applies at once
    return ok(out, "Schedule saved.")


@router.post("/{key}/run")
async def run_job(key: str, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    svc.options(db, key)                    # 404 for an unknown job
    pool = await get_arq_pool()
    await pool.enqueue_job("run_scheduled_job_task", key)
    return ok({"key": key, "started": True}, "Started. Refresh in a minute to see the result.")
