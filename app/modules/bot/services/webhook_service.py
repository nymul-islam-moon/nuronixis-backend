"""Webhook processing service with proper error handling and logging."""
import json
import uuid
from datetime import datetime
from typing import Optional, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app import models
from app.constants import WebhookEventStatus
from app.core.logger import webhook_logger, error_logger, database_logger
from app.modules.bot.repositories import webhook_event_repo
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


class PageNotFoundError(WebhookProcessingError):
    """Raised when page is not found in database."""
    def __init__(self, page_id: str):
        super().__init__(f"Page {page_id} not found", "PAGE_NOT_FOUND")


def create_webhook_event_record(
    db: Session,
    page_id: str,
    event_type: str,
    sender_psid: Optional[str] = None,
    status: WebhookEventStatus = WebhookEventStatus.RECEIVED,
    signature_valid: bool = True,
) -> models.WebhookEvent:
    """Create a webhook event record for tracking and debugging.

    Args:
        db: Database session
        page_id: Meta page ID
        event_type: Type of webhook event (message, postback, etc)
        sender_psid: Customer PSID
        status: Current processing status
        signature_valid: Whether signature was valid

    Returns:
        Created WebhookEvent record
    """
    try:
        event = models.WebhookEvent(
            id=uuid.uuid4(),
            page_id=page_id,
            event_type=event_type,
            sender_psid=sender_psid,
            status=status,
            signature_valid=signature_valid,
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        webhook_logger.info(
            f"Created webhook event: id={event.id} page_id={page_id} "
            f"type={event_type} status={status}"
        )
        return event
    except SQLAlchemyError as e:
        database_logger.error(f"Failed to create webhook event: {str(e)}")
        db.rollback()
        raise


def update_webhook_event(
    db: Session,
    event_id: uuid.UUID,
    status: str,
    error_message: Optional[str] = None,
    error_details: Optional[Dict[str, Any]] = None,
    response_sent: bool = False,
) -> None:
    """Update webhook event status and error information.

    Args:
        db: Database session
        event_id: WebhookEvent ID
        status: New status
        error_message: Error message if failed
        error_details: Detailed error info
        response_sent: Whether response was sent
    """
    try:
        event = webhook_event_repo.get_by_id(db, event_id)

        if not event:
            webhook_logger.warning(f"WebhookEvent {event_id} not found for update")
            return

        event.status = status
        event.processed_at = datetime.utcnow()
        if error_message:
            event.error_message = error_message
        if error_details:
            event.error_details = error_details
        event.response_sent = response_sent
        db.commit()
        db.refresh(event)

        webhook_logger.info(
            f"Updated webhook event: id={event_id} status={status} "
            f"has_error={bool(error_message)}"
        )
    except SQLAlchemyError as e:
        database_logger.error(f"Failed to update webhook event {event_id}: {str(e)}")
        db.rollback()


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

    Returns:
        Dict with success status and optional error info
    """
    sender = (event_data.get("sender") or {}).get("id")
    message = event_data.get("message") or {}
    text = message.get("text")
    is_echo = message.get("is_echo")

    webhook_logger.debug(
        f"Processing message event: page={page_id} sender={sender} "
        f"text_len={len(text) if text else 0} is_echo={is_echo}"
    )

    # Create webhook event record
    try:
        webhook_event = create_webhook_event_record(
            db,
            page_id=page_id,
            event_type="message",
            sender_psid=sender,
            status=WebhookEventStatus.PROCESSING,
        )
    except Exception as e:
        return {
            "success": False,
            "error": {"page_id": page_id, "error": f"Failed to create event record: {str(e)}"},
        }

    # Validate event — text or attachment-only (photo/sticker) messages are
    # both answered by the bot.
    if not sender or (text is None and not message.get("attachments")):
        webhook_logger.debug(f"Skipping event: missing sender or text")
        try:
            update_webhook_event(
                db,
                webhook_event.id,
                status=WebhookEventStatus.PROCESSED,
            )
        except Exception:
            pass
        return {"success": False, "error": {"page_id": page_id, "error": "Missing sender or text"}}

    if is_echo:
        webhook_logger.debug(f"Skipping echo message from {sender}")
        try:
            update_webhook_event(
                db,
                webhook_event.id,
                status=WebhookEventStatus.PROCESSED,
            )
        except Exception:
            pass
        return {"success": False, "error": {"page_id": page_id, "error": "Echo message skipped"}}

    # Queue message processing
    try:
        webhook_logger.info(
            f"Queueing message processing: event={webhook_event.id} "
            f"sender={sender} page={page_id}"
        )
        # Message will be processed asynchronously by the webhook handler
        # via background_tasks.add_task(process_messaging_event, event_data, page_id)
        return {
            "success": True,
            "event_id": str(webhook_event.id),
        }
    except Exception as e:
        error_logger.error(f"Error queueing message: {str(e)}")
        try:
            update_webhook_event(
                db,
                webhook_event.id,
                status=WebhookEventStatus.FAILED,
                error_message=str(e),
            )
        except Exception:
            pass
        return {
            "success": False,
            "error": {"page_id": page_id, "error": str(e)},
        }


def close_webhook_events(updates: list[tuple[str, str, Optional[str]]]) -> None:
    """Finalize webhook_events rows from outside a request session.

    `updates` is a list of (event_id, status, error_message). Runs in a
    worker thread (router) or the ARQ worker; opens its own session."""
    if not updates:
        return
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        for event_id, status, error_message in updates:
            try:
                update_webhook_event(
                    db,
                    uuid.UUID(str(event_id)),
                    status=status,
                    error_message=error_message,
                )
            except Exception as exc:  # noqa: BLE001 — audit trail must never break ingest
                database_logger.error(f"Failed to close webhook event {event_id}: {exc}")
    finally:
        db.close()
