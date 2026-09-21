"""Admin CRUD for the single Server Settings record (Phase 1 — subscription/
server capacity redesign). One server, admin edits it in place; every
subscription plan's product capacity is computed against this record."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok
from app.modules.billing.repositories import server_config_repo
from app.modules.billing.services import server_capacity_service
from app.modules.billing.services import message_cost_service
from app.modules.billing.services import product_cost_service
from app.schemas_admin import ServerConfigIn, ServerConfigOut
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/server-config", tags=["admin:server-config"])
_ADMIN = auth.get_current_admin


def _to_out(db: Session) -> ServerConfigOut:
    cap = server_capacity_service.get_capacity(db)
    rate = message_cost_service.usd_to_bdt_rate()
    msg_cost = message_cost_service.worst_case_message_cost(usd_to_bdt=rate)
    product_llm_cost = product_cost_service.worst_case_product_llm_cost(usd_to_bdt=rate)

    if not cap.configured:
        return ServerConfigOut(
            configured=False,
            cost_per_message_bdt=msg_cost.total_bdt,
            cost_per_product_llm_bdt=product_llm_cost.total_bdt,
        )

    cost_per_product_total = round(cap.cost_per_product_bdt + product_llm_cost.total_bdt, 6)

    return ServerConfigOut(
        configured=True,
        server_name=cap.server.name,
        server_size_gb=cap.server.size_gb,
        server_price_bdt=cap.server.price_bdt,
        server_duration_days=cap.server.duration_days,
        cost_per_gb_bdt=cap.cost_per_gb_bdt,
        cost_per_product_storage_bdt=cap.cost_per_product_bdt,
        cost_per_product_llm_bdt=product_llm_cost.total_bdt,
        cost_per_product_bdt=cost_per_product_total,
        total_product_capacity=cap.total_product_capacity,
        allocated_product_slots=cap.allocated_product_slots,
        remaining_product_capacity=cap.remaining_product_capacity,
        cost_per_message_bdt=msg_cost.total_bdt,
    )


@router.get("", response_model=ApiResponse[ServerConfigOut])
def get_server_config(
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    return ok(_to_out(db), "Server config retrieved.")


@router.put("", response_model=ApiResponse[ServerConfigOut])
def set_server_config(
    data: ServerConfigIn,
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    server_config_repo.set_server(
        db,
        server_name=data.server_name,
        server_size_gb=data.server_size_gb,
        server_price_bdt=data.server_price_bdt,
        server_duration_days=data.server_duration_days,
    )
    system_log(
        "server_config_updated",
        server_name=data.server_name,
        server_size_gb=data.server_size_gb,
        server_price_bdt=data.server_price_bdt,
        server_duration_days=data.server_duration_days,
        by_admin=admin.email,
    )
    return ok(_to_out(db), "Server settings saved.")
