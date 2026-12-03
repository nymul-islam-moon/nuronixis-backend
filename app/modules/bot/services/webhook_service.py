"""Webhook processing service with proper error handling and logging."""
import json
import uuid
from datetime import datetime, timedelta
from typing import Optional, Dict, Any
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app import models
from app.constants import WebhookEventStatus
from app.core.logger import webhook_logger, error_logger, database_logger
from app.integrations import scheduler_state, webhook_recent
from app.modules.bot.services import inbox_recorder
from app.modules.pages.services import page_service
from app.modules.customers.services import waiting_service


class WebhookProcessingError(Exception):
    """Base exception for webhook processing errors."""
    def __init__(self, message: str, error_code: str = "WEBHOOK_ERROR"):
        self.message = message
        self.error_code = error_code
        super().__init__(message)


class SignatureValidationError(WebhookProcessingError):
    """Raised when webhook signature validation fails."""
    def __init__(self, message: str = "Invalid webhook signature"):
        super().__init__(message, "SIGNATURE_INVALID")


def record_webhook_events(db: Session, rows: list[dict]) -> None:
    """Save finished webhook records. Handled messages go to Redis (integrations/webhook_recent, no database
    work); failed ones go to Postgres in ONE statement and ONE commit. If Redis is down, everything goes to Postgres.

    Each row: id, page_id (Meta's), event_type, sender_psid, status, error_message (optional)."""
    if not rows:
        return
    now = datetime.utcnow()
    scheduler_state.mark_due_at(scheduler_state.CUSTOMER_DATA, now + timedelta(hours=24))
    ok = [r for r in rows if r["status"] != WebhookEventStatus.FAILED.value]
    to_db = [r for r in rows if r["status"] == WebhookEventStatus.FAILED.value]
    if ok and not webhook_recent.add(ok):
        to_db += ok
    if to_db:
        _save_rows(db, to_db, now)
    webhook_logger.info(f"Saved {len(rows)} webhook event(s): status={rows[0]['status']}")


def _save_rows(db: Session, rows: list[dict], now: datetime) -> None:
    """One INSERT ... ON CONFLICT: a row left open by the older receive-time insert is updated, not duplicated."""
    from sqlalchemy.dialects.postgresql import insert
    stmt = insert(models.WebhookEvent).values([{
        "id": r["id"], "page_id": r["page_id"], "event_type": r["event_type"], "sender_psid": r.get("sender_psid"),
        "status": r["status"], "error_message": r.get("error_message"), "signature_valid": True,
        "response_sent": False, "created_at": now, "processed_at": now,
    } for r in rows])
    stmt = stmt.on_conflict_do_update(index_elements=[models.WebhookEvent.id], set_={
        "status": stmt.excluded.status, "processed_at": stmt.excluded.processed_at,
        "error_message": func.coalesce(stmt.excluded.error_message, models.WebhookEvent.error_message),
    })
    try:
        db.execute(stmt)
        db.commit()
    except SQLAlchemyError as e:
        database_logger.error(f"Failed to save webhook events: {str(e)}")
        db.rollback()
        raise


def process_webhook_payload(
    db: Session,
    raw_payload: bytes,
    signature_valid: bool,
) -> Dict[str, Any]:
    """Process a webhook payload from Meta.

    Args:
        db: Database session
        raw_payload: Raw webhook payload bytes
        signature_valid: Whether signature validation passed

    Returns:
        Dict with processing status and results

    Raises:
        WebhookProcessingError: On validation or processing errors
    """
    webhook_logger.info(
        f"Processing webhook payload: size={len(raw_payload)} bytes "
        f"signature_valid={signature_valid}"
    )

    # Parse JSON
    try:
        data = json.loads(raw_payload or b"{}")
        webhook_logger.info(f"Parsed webhook JSON: object={data.get('object')}")
    except json.JSONDecodeError as e:
        error_logger.error(f"Failed to parse webhook JSON: {str(e)}")
        raise WebhookProcessingError("Invalid JSON payload", "JSON_PARSE_ERROR")

    # Validate signature
    if not signature_valid:
        webhook_logger.warning("Webhook signature validation failed")
        raise SignatureValidationError()

    # Process entries
    results = {
        "total_events": 0,
        "processed_events": 0,
        "failed_events": 0,
        "errors": [],
        # mid -> webhook_events.id, so the router can close each row once it
        # knows whether the message was queued, deduplicated or dropped.
        "event_ids": {},
    }

    if data.get("object") != "page":
        webhook_logger.info(f"Ignoring non-page webhook: object={data.get('object')}")
        return results

    for entry in data.get("entry", []):
        page_id = str(entry.get("id"))
        messaging_events = entry.get("messaging", [])

        webhook_logger.info(
            f"Processing page {page_id}: {len(messaging_events)} messaging events"
        )

        # Verify page exists in database — log warning but don't block the webhook.
        # process_messaging_event handles the page-not-found case gracefully.
        page = None
        try:
            page = page_service.get_page_by_meta_id(db, page_id)

            if not page:
                webhook_logger.warning(
                    f"[WEBHOOK] Page meta_page_id={page_id} not registered in DB — "
                    f"events will be dropped by messenger service"
                )
        except SQLAlchemyError as e:
            database_logger.error(f"Database error checking page {page_id}: {str(e)}")
            db.rollback()

        # Process each message event
        for event_data in messaging_events:
            if (event_data.get("message") or {}).get("is_echo"):
                # A message sent from the Page (message_echoes): shown in the owner's Messages screen,
                # never queued and never given an audit row.
                owner_psid = inbox_recorder.record_echo(page_id, event_data)
                if owner_psid and page is not None:
                    try:                    # the owner answered in Messenger / Business Suite: a wait ends
                        waiting_service.finish_for_psid(db, page.id, owner_psid, "Answered")
                    except SQLAlchemyError:
                        db.rollback()
                continue
            try:
                result = _process_message_event(db, page_id, event_data)
                results["total_events"] += 1
                _mid = (event_data.get("message") or {}).get("mid")
                if _mid and result.get("event_id"):
                    results["event_ids"][_mid] = result["event_id"]

                if result["success"]:
                    results["processed_events"] += 1
                else:
                    results["failed_events"] += 1
                    results["errors"].append(result["error"])
            except Exception as e:
                results["total_events"] += 1
                results["failed_events"] += 1
                error_logger.error(f"Error processing event in page {page_id}: {str(e)}")
                results["errors"].append({
                    "page_id": page_id,
                    "error": str(e),
                })

    return results


def _process_message_event(db: Session, page_id: str, event_data: Dict) -> Dict:
    """Process a single message event.

    Nothing is written when the message arrives: it only gets an id (`event_id`), which travels with the queued job.
    The one webhook record is saved when the message has been handled, with its final status (record_webhook_events).

    Returns:
        Dict with success status and optional error info
    """
    sender = (event_data.get("sender") or {}).get("id")
    message = event_data.get("message") or {}
    text = message.get("text")
    is_echo = message.get("is_echo")
    event_id = uuid.uuid4()

    webhook_logger.debug(
        f"Processing message event: page={page_id} sender={sender} "
        f"text_len={len(text) if text else 0} is_echo={is_echo}"
    )

    def finished(status: str, error_message: Optional[str] = None) -> None:
        try:
            record_webhook_events(db, [{"id": event_id, "page_id": page_id, "event_type": "message",
                                        "sender_psid": sender, "status": status, "error_message": error_message}])
        except Exception:  # noqa: BLE001 — the audit record must never break ingest
            pass

    # Validate event — text or attachment-only (photo/sticker) messages are
    # both answered by the bot.
    if not sender or (text is None and not message.get("attachments")):
        webhook_logger.debug("Skipping event: missing sender or text")
        finished(WebhookEventStatus.PROCESSED.value)
        return {"success": False, "error": {"page_id": page_id, "error": "Missing sender or text"}}

    if is_echo:
        webhook_logger.debug(f"Skipping echo message from {sender}")
        finished(WebhookEventStatus.PROCESSED.value)
        return {"success": False, "error": {"page_id": page_id, "error": "Echo message skipped"}}

    # Queue message processing
    try:
        webhook_logger.info(f"Queueing message processing: event={event_id} sender={sender} page={page_id}")
        # Message will be processed asynchronously by the ARQ worker (webhook_worker.process_webhook_event_task).
        return {
            "success": True,
            "event_id": str(event_id),
        }
    except Exception as e:
        error_logger.error(f"Error queueing message: {str(e)}")
        finished(WebhookEventStatus.FAILED.value, str(e))
        return {
            "success": False,
            "error": {"page_id": page_id, "error": str(e)},
        }


def close_webhook_events(updates: list[tuple[str, str, Optional[str], str, Optional[str]]]) -> None:
    """Save the final webhook records from outside a request session, in ONE statement and ONE commit.

    `updates` is a list of (event_id, page_id, sender_psid, status, error_message). Runs in a worker thread
    (router) or the ARQ worker; opens its own session."""
    if not updates:
        return
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        record_webhook_events(db, [
            {"id": uuid.UUID(str(event_id)), "page_id": page_id, "event_type": "message", "sender_psid": sender,
             "status": status, "error_message": error_message}
            for event_id, page_id, sender, status, error_message in updates
        ])
    except Exception as exc:  # noqa: BLE001 — audit trail must never break ingest
        database_logger.error(f"Failed to save webhook events: {exc}")
    finally:
        db.close()
