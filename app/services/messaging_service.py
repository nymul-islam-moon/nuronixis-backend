"""Messaging Service - Customer-Facing Messaging Operations.

Encapsulates:
- List messages received
- Send message reply
- Message history

Note: Distinct from webhook event processing (which happens in messenger.py).
This is for customer-initiated messaging API calls.
"""

from sqlalchemy.orm import Session
from typing import List, Dict, Any, Optional
from uuid import UUID

from app import models
from app.services.base_service import BaseService


class MessagingService(BaseService):
    """Manages customer messaging (sending/receiving via Messenger API)."""

    def list_messages(
        self,
        customer_id: UUID,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """List recent messages received for this customer's pages.

        Args:
            customer_id: Business customer UUID
            limit: Max messages to return

        Returns:
            List of message dicts
        """
        self.log_info(f"Listing messages", extra={"customer_id": str(customer_id), "limit": limit})

        # Get customer's pages
        pages = self.db.query(models.Page).filter(
            models.Page.customer_id == customer_id
        ).all()

        page_ids = [p.id for p in pages]

        if not page_ids:
            return []

        # Get recent messages for these pages
        # Note: This assumes messages are stored somewhere (currently they're in-memory)
        # Placeholder for actual message retrieval logic
        messages = []

        return messages

    def send_message(
        self,
        customer_id: UUID,
        recipient_psid: str,
        text: str
    ) -> Dict[str, Any]:
        """Send message to customer via Messenger.

        Args:
            customer_id: Business customer UUID
            recipient_psid: Recipient Messenger PSID
            text: Message text

        Returns:
            {"status": "sent" | "failed", "message_id": str, "error": str (if failed)}
        """
        self.log_info(
            f"Sending message",
            extra={"customer_id": str(customer_id), "recipient": recipient_psid}
        )

        # Get customer's default page (or first page)
        page = self.db.query(models.Page).filter(
            models.Page.customer_id == customer_id
        ).first()

        if not page:
            self.log_warning(f"No page configured", extra={"customer_id": str(customer_id)})
            return {
                "status": "failed",
                "error": "No Meta page configured for this customer"
            }

        # Delegate to existing messenger module for actual sending
        from app import messenger
        from app.messenger import send_text_message

        try:
            result = send_text_message(
                psid=recipient_psid,
                text=text,
                page_id=page.meta_page_id,
                access_token=page.meta_page_access_token
            )

            self.log_info(
                f"Message sent successfully",
                extra={"recipient": recipient_psid, "message_id": result.get("message_id")}
            )

            return {
                "status": "sent",
                "message_id": result.get("message_id")
            }

        except Exception as e:
            self.log_error(f"Message send failed", exc=e, extra={"recipient": recipient_psid})
            return {
                "status": "failed",
                "error": str(e)
            }

    def get_message_history(
        self,
        customer_id: UUID,
        psid: str,
        limit: int = 20
    ) -> List[Dict[str, Any]]:
        """Get message history with a specific customer.

        Args:
            customer_id: Business customer UUID
            psid: Customer's Messenger PSID
            limit: Max messages

        Returns:
            List of messages (oldest first)
        """
        self.log_info(
            f"Getting message history",
            extra={"customer_id": str(customer_id), "psid": psid}
        )

        # Placeholder: Currently messages are in-memory, not persisted
        # In production, would query from database
        return []
