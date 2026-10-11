"""Meta webhook routes — GET /webhook (verify), POST /webhook (receive),
plus dev + admin helpers around the same bot ingest path."""
import asyncio
import os
import json
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status, Request, Query, BackgroundTasks
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app import models
from app.core.database import get_db, SessionLocal
from app.core.api_response import ok
from app.core.auth import get_current_admin
from app.core.logger import webhook_logger, error_logger
from app.integrations.meta_graph import valid_webhook_signature
from app.integrations.redis_dedup import claim_mid, claim_frequency, release_mid
from app.integrations.arq_queue import enqueue_weighted, queue_depth
from app.core.settings import settings
from app.modules.bot.services import recent_messages
from app.modules.bot.services.messenger import process_messaging_event
from app.modules.bot.services.webhook_service import (
    close_webhook_events,
    process_webhook_payload,
    WebhookProcessingError,
    SignatureValidationError,
)
from app.modules.bot.repositories import webhook_event_repo
from app.modules.pages.services import page_service


router = APIRouter(tags=["webhook"])


def _process_webhook_payload_in_thread(raw_payload: bytes, signature_valid: bool) -> dict:
    """Runs in a thread-pool worker. Opens its own DB session so SQLAlchemy
    sessions are never shared across threads (same pattern as
    batch_enrichment_orchestrator._enrich_in_thread)."""
    db = SessionLocal()
    try:
        return process_webhook_payload(db, raw_payload, signature_valid)
    finally:
        db.close()


# ── Meta webhook activation ────────────────────────────────────────────────

@router.get("/webhook")
def webhook_verify(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """Meta calls this once to activate the webhook; echo the challenge if
    the verify token matches the app's token in .env."""
    if hub_mode == "subscribe" and hub_verify_token == os.getenv("META_WEBHOOK_VERIFY_TOKEN"):
        return PlainTextResponse(hub_challenge or "")
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Webhook verification failed")


# ── Meta webhook ingest ────────────────────────────────────────────────────

@router.post("/webhook")
async def webhook_receive(
    request: Request,
):
    raw = await request.body()
    signature_header = request.headers.get("X-Hub-Signature-256", "")

    # S4.M3 — hard-enforce X-Hub-Signature-256 by default. DEV_MODE=1 in
    # .env bypasses the check so local admins can hit the endpoint without
    # a real Meta app secret; the bypass is logged loudly for the audit trail.
    app_secret = os.getenv("META_APP_SECRET", "")
    dev_bypass = os.getenv("DEV_MODE") and not app_secret
    if dev_bypass:
        webhook_logger.warning(
            "Webhook signature check BYPASSED — DEV_MODE=1 and no META_APP_SECRET set."
        )
        signature_valid = True
    else:
        signature_valid = valid_webhook_signature(raw, signature_header, app_secret)

    webhook_logger.info(
        f"Webhook received: size={len(raw)} bytes, signature_valid={signature_valid}"
    )

    try:
        # Sync DB work (WebhookEvent inserts/updates) offloaded to a thread
        # so it never blocks the event loop other concurrent requests share.
        results = await asyncio.to_thread(_process_webhook_payload_in_thread, raw, signature_valid)

        webhook_logger.info(
            f"Webhook processing complete: "
            f"total={results['total_events']} "
            f"processed={results['processed_events']} "
            f"failed={results['failed_events']}"
        )

        # S9.M2 — enqueue message processing to the ARQ worker instead of
        # running it in-process via BackgroundTasks. Keeps `POST /webhook`
        # under Meta's ~5s ack budget even when the intent cascade is slow.
        #
        # Each event is handled in its own try: a failure on one message must
        # not skip the rest of Meta's batch. If any message could not be
        # queued we release its dedup claim and answer 500, so Meta redelivers
        # the batch; messages that were queued are dropped as duplicates on
        # that redelivery.
        dropped_duplicates = 0
        enqueued = 0
        enqueue_failures = 0
        event_ids = results.get("event_ids", {})
        closes: list[tuple[str, str, Optional[str]]] = []
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        if data.get("object") == "page":
            # Worker-allocation redesign — weighted-fair enqueue,
            # messages only. Checked once per webhook POST (Meta
            # batches events; contention doesn't meaningfully change
            # within one request) rather than per message. A page's
            # plan weight is only looked up (one indexed DB query) when
            # the room is actually contended — the common case (room
            # not contended) costs one cheap Redis ZCARD and nothing
            # else, so this never threatens the 5s ack budget.
            room_contended = False
            if settings.server_configured:
                try:
                    room_contended = await queue_depth() >= settings.total_workers
                except Exception as e:
                    error_logger.error(f"Queue depth check failed: {str(e)}")

            for entry in data.get("entry", []):
                page_id = str(entry.get("id"))
                for event in entry.get("messaging", []):
                    sender = (event.get("sender") or {}).get("id")
                    message = event.get("message") or {}
                    text = message.get("text")
                    attachments = message.get("attachments")

                    # Text OR attachment-only messages (photo, sticker, a
                    # screenshot of a product). The orchestrator answers
                    # attachments with a polite "please type it" reply.
                    if not (sender and (text is not None or attachments) and not message.get("is_echo")):
                        continue

                    mid = message.get("mid")
                    claimed = False
                    try:
                        # S9.M1 — Meta retries redelivery when we're slow to
                        # 200. Redis SET NX EX gives us exactly-once ingest
                        # per mid inside a 24 h window.
                        if not await claim_mid(mid):
                            dropped_duplicates += 1
                            if mid in event_ids:
                                closes.append((event_ids[mid], "processed", "duplicate delivery — already handled"))
                            continue
                        claimed = True
                        # Phase 2 (subscription cost fix) — per-sender
                        # flood cap. Checked here, before enqueue, so a
                        # burst of distinct messages never becomes a
                        # burst of ARQ jobs / LLM calls.
                        if not await claim_frequency(sender, page_id):
                            dropped_duplicates += 1
                            if mid in event_ids:
                                closes.append((event_ids[mid], "failed", "dropped: sender over per-minute message cap"))
                            continue
                        recent_messages.add({
                            "page_id": page_id,
                            "from_psid": sender,
                            "text": text if text is not None else "[attachment]",
                            "mid": mid,
                            "received_at": datetime.utcnow().isoformat() + "Z",
                        })
                        weight = 1
                        if room_contended:
                            from app.core.database import SessionLocal
                            from app.modules.billing.services import server_capacity_service
                            _db = SessionLocal()
                            try:
                                weight = server_capacity_service.worker_weight_for_meta_page(_db, page_id)
                            finally:
                                _db.close()
                        await enqueue_weighted(
                            "process_webhook_event_task", event, page_id,
                            event_ids.get(mid),
                            worker_weight=weight,
                        )
                        enqueued += 1
                        webhook_logger.debug(
                            f"Enqueued message processing: page={page_id} sender={sender}"
                        )
                    except Exception as e:
                        enqueue_failures += 1
                        error_logger.error(
                            f"Error enqueueing message processing: page={page_id} mid={mid}: {str(e)}",
                            exc_info=True,
                        )
                        if claimed:
                            await release_mid(mid)
                        if mid in event_ids:
                            closes.append((event_ids[mid], "failed", f"could not queue: {str(e)[:200]}"))

        if closes:
            try:
                await asyncio.to_thread(close_webhook_events, closes)
            except Exception as e:
                error_logger.error(f"Failed to close webhook audit rows: {str(e)}")

        if enqueue_failures:
            # Non-2xx makes Meta redeliver the whole POST later.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"{enqueue_failures} message(s) could not be queued",
            )

        return {
            "status": "ok",
            "processed": results["processed_events"],
            "enqueued": enqueued,
            "dropped_duplicates": dropped_duplicates,
        }

    except HTTPException:
        raise
    except SignatureValidationError as e:
        # S4.M3 — unsigned / bad-signature POST → 401. Distinct from other
        # webhook errors so security probes get a clear signal.
        webhook_logger.warning(
            f"Webhook signature rejected: header_present={bool(signature_header)}"
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail=e.message or "Invalid webhook signature")
    except WebhookProcessingError as e:
        webhook_logger.warning(f"Webhook processing error: {e.message} ({e.error_code})")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=e.message)
    except Exception as e:
        error_logger.error(f"Unexpected webhook error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Webhook processing failed")


# ── Dev-only test injector ────────────────────────────────────────────────

@router.post("/webhook/test-message")
def webhook_test_message(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    page_id: str = Query(...),
    psid: str = Query(...),
    text: str = Query(...),
):
    """Development endpoint to simulate webhook messages without Meta.

    Usage: POST /webhook/test-message?page_id=12345&psid=67890&text=hello
    """
    if not os.getenv("DEV_MODE"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Dev endpoint not enabled")

    webhook_logger.info(f"Test message: page_id={page_id} psid={psid} text={text[:50]}")

    try:
        page = page_service.get_page_by_meta_id(db, page_id)
        if not page:
            webhook_logger.warning(f"Page {page_id} not found")
            raise HTTPException(status_code=404, detail=f"Page {page_id} not found")

        event = {
            "sender": {"id": psid},
            "message": {"text": text, "mid": f"test_{uuid.uuid4()}"},
        }

        recent_messages.add({
            "page_id": page_id,
            "from_psid": psid,
            "text": text,
            "mid": event["message"]["mid"],
            "received_at": datetime.utcnow().isoformat() + "Z",
        })

        background_tasks.add_task(process_messaging_event, event, page_id)
        webhook_logger.info("Test message queued successfully")

        return ok({"message_id": event["message"]["mid"]}, "Test message queued")

    except HTTPException:
        raise
    except Exception as e:
        error_logger.error(f"Test message error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to queue test message")


# ── Recent-messages inspector ──────────────────────────────────────────────

@router.get("/webhook/messages")
def get_recent_messages(
    limit: int = Query(200),
    admin: models.Admin = Depends(get_current_admin),
):
    """View recent messages received via webhook. Admin-only, and only when
    DEV_MODE is set — it exposes raw customer text (names, phones, payment
    ids) and is a debugging aid, not a production view."""
    if not os.getenv("DEV_MODE"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Dev endpoint not enabled")
    webhook_logger.debug(f"Fetching recent messages (limit={limit})")
    return ok(
        {
            "messages": recent_messages.list_recent(limit),
            "count": recent_messages.count(),
        },
        "Recent messages retrieved",
    )


# ── Admin: audit event history ─────────────────────────────────────────────

@router.get("/admin/webhook/events")
def get_webhook_events(
    page_id: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    limit: int = Query(50),
    offset: int = Query(0),
    admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Admin endpoint to view webhook event history."""
    webhook_logger.info(f"Fetching webhook events: page_id={page_id} status={status_filter}")

    try:
        events, total = webhook_event_repo.list_paginated(
            db, page_id=page_id, status_filter=status_filter,
            offset=offset, limit=limit,
        )
        return ok(
            {
                "events": [
                    {
                        "id": str(e.id),
                        "page_id": e.page_id,
                        "event_type": e.event_type,
                        "sender_psid": e.sender_psid,
                        "message_text": e.message_text,
                        "status": e.status,
                        "signature_valid": e.signature_valid,
                        "error_message": e.error_message,
                        "created_at": e.created_at.isoformat() if e.created_at else None,
                        "processed_at": e.processed_at.isoformat() if e.processed_at else None,
                    }
                    for e in events
                ],
                "pagination": {
                    "total": total,
                    "offset": offset,
                    "limit": limit,
                    "has_next": (offset + limit) < total,
                },
            },
            "Webhook events retrieved",
        )
    except Exception as e:
        error_logger.error(f"Error fetching webhook events: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch webhook events")
