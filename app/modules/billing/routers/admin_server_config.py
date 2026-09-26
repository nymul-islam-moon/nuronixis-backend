"""Admin read-only view of the single Server record (subscription/server
capacity redesign). Server specs are .env-driven now (SERVER_NAME/
SERVER_CORES/SERVER_SIZE_GB/SERVER_PRICE_BDT/SERVER_DURATION_DAYS — see
app.core.settings) — ARQ's worker concurrency can only be set when a
process starts, so there is no live "apply" step to build a PUT/form
around. This router only reads: server specs, storage/cost math, and the
live worker pool (total/busy/free)."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.settings import settings
from app.core.api_response import ApiResponse, ok
from app.integrations.arq_queue import count_busy_workers, queue_depth
from app.modules.billing.services import server_capacity_service
from app.modules.billing.services import message_cost_service
from app.modules.billing.services import product_cost_service
from app.schemas_admin import ServerConfigOut

router = APIRouter(prefix="/api/admin/server-config", tags=["admin:server-config"])
_ADMIN = auth.get_current_admin


async def _to_out(db: Session) -> ServerConfigOut:
    cap = server_capacity_service.get_capacity(db)
    rate = message_cost_service.usd_to_bdt_rate()
    msg_cost = message_cost_service.worst_case_message_cost(usd_to_bdt=rate)
    product_llm_cost = product_cost_service.worst_case_product_llm_cost(usd_to_bdt=rate)
    cost_per_product_total = round(cap.cost_per_product_bdt + product_llm_cost.total_bdt, 6)

    total_workers = settings.total_workers
    busy_workers = await count_busy_workers() if settings.server_configured else 0
    # Busy can only ever be reported up to the room size — a stale/expired
    # in-progress key past a container restart with a smaller room, or a
    # brief race right after a config change, should never show more busy
    # than total.
    busy_workers = min(busy_workers, total_workers)
    queued = await queue_depth() if settings.server_configured else 0

    # Sell-side commitment (independent of the live busy/free numbers above).
    demand = server_capacity_service.total_worker_demand_status(db, worker_weight=0)
    workers_committed = demand["committed"]
    workers_free_to_sell = max(0, total_workers - workers_committed) if demand["configured"] else 0

    return ServerConfigOut(
        configured=cap.configured,
        server_name=cap.server.name if cap.server else None,
        server_size_gb=cap.server.size_gb if cap.server else None,
        server_price_bdt=cap.server.price_bdt if cap.server else None,
        server_duration_days=cap.server.duration_days if cap.server else None,
        cost_per_gb_bdt=cap.cost_per_gb_bdt,
        cost_per_product_storage_bdt=cap.cost_per_product_bdt,
        cost_per_product_llm_bdt=product_llm_cost.total_bdt,
        cost_per_product_bdt=cost_per_product_total,
        total_product_capacity=cap.total_product_capacity,
        allocated_product_slots=cap.allocated_product_slots,
        remaining_product_capacity=cap.remaining_product_capacity,
        cost_per_message_bdt=msg_cost.total_bdt,
        worker_room_configured=settings.server_configured,
        server_cores=settings.SERVER_CORES,
        total_workers=total_workers,
        busy_workers=busy_workers,
        free_workers=max(0, total_workers - busy_workers),
        queued_jobs=queued,
        workers_committed=workers_committed,
        workers_free_to_sell=workers_free_to_sell,
    )


@router.get("", response_model=ApiResponse[ServerConfigOut])
async def get_server_config(
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    return ok(await _to_out(db), "Server config retrieved.")
