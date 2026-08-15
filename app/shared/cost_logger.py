"""Central cost-logging helper. Every OpenAI/embedding/API call the platform
makes should call log_cost() so admin can see per-page P&L.

Master plan section 8 (cost_logs) + section 12.3 R9.
"""
import os
import uuid
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app import models

# 1 USD → BDT. Sourced from .env with a safe fallback for local dev.
def _usd_to_bdt() -> Decimal:
    try:
        return Decimal(os.getenv("USD_TO_BDT_RATE", "120"))
    except Exception:
        return Decimal("120")


def log_cost(
    db: Session,
    *,
    page_id: Optional[uuid.UUID],
    operation: str,
    cost_usd: Optional[float] = None,
    cost_bdt: Optional[float] = None,
    model: Optional[str] = None,
    tokens_input: Optional[int] = None,
    tokens_output: Optional[int] = None,
    endpoint: Optional[str] = None,
    extra: Optional[dict] = None,
    commit: bool = True,
) -> models.CostLog:
    """Record one cost event. Either cost_usd or cost_bdt must be provided;
    the other is derived from USD_TO_BDT_RATE. Silently swallows DB errors so
    a logging failure never brings down a webhook."""
    if cost_bdt is None and cost_usd is not None:
        cost_bdt = float(Decimal(str(cost_usd)) * _usd_to_bdt())
    if cost_usd is None and cost_bdt is not None:
        rate = _usd_to_bdt()
        cost_usd = float(Decimal(str(cost_bdt)) / rate) if rate > 0 else None

    row = models.CostLog(
        page_id=page_id,
        operation=operation,
        model=model,
        tokens_input=tokens_input,
        tokens_output=tokens_output,
        cost_usd=Decimal(str(cost_usd)) if cost_usd is not None else None,
        cost_bdt=Decimal(str(cost_bdt or 0)),
        endpoint=endpoint,
        extra=extra or {},
    )
    try:
        db.add(row)
        if commit:
            db.commit()
            db.refresh(row)
    except Exception as exc:
        # Never let logging kill the request path.
        try:
            db.rollback()
        except Exception:
            pass
        print(f"[COST_LOG] failed to record: {exc}", flush=True)
    return row


# Anchor per-message cost (blueprint section 12 (Observability)). This is the aggregate
# per-webhook message cost; used until we have per-call instrumentation.
ANCHOR_PER_MESSAGE_BDT = 0.051
