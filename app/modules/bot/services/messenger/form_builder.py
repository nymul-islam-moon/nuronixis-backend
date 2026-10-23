"""Messenger checkout-form builder.

Assembles the copy-and-fill order form the customer sees on Messenger.
Layout is sectioned (Contact / Address / Payment) with Bangla headers so
the two phone fields are visually distinct: Contact Phone (delivery
callback) vs Payer Phone (bKash/Nagad account they paid from).

The address section is dynamic — page owners choose which fields to
collect via `BusinessProfile.address_field_config`. Only enabled fields
appear here; the parser mirrors the same config.
"""
from __future__ import annotations

from typing import Optional

from app.modules.bot.messages import msg
from app.modules.pages.services import address_fields


def _label(key: str) -> str:
    """One-hop lookup into the message registry so we never hard-code
    English/Bangla labels here."""
    return msg.get(f"form.label.{key}")


def _line(label: str, value: str = "", hint: str = "") -> str:
    suffix = f" {hint}" if hint else ""
    return f"{label}:{suffix} {value}".rstrip()


def build_form_body(
    address_config: list | None,
    saved: Optional[dict] = None,
) -> str:
    """Render the full form. `saved` (if given) pre-fills all values; the
    Transaction ID line is always blank because it's per-order.

    Sections are separated by blank lines so the customer's copy-paste
    reply preserves the visual grouping.
    """
    saved = saved or {}
    enabled = address_fields.enabled_fields(address_config)

    contact = [
        msg.get("form.section.contact"),
        _line(_label("name"), saved.get("customer_name", "")),
        _line(_label("contact_phone"), saved.get("phone", "")),
    ]

    address_lines = [msg.get("form.section.address")]
    for item in enabled:
        key = item["key"]
        address_lines.append(_line(_label(key), saved.get(key, "")))

    payment = [
        msg.get("form.section.payment"),
        _line(_label("payment_method"), saved.get("payment_method", "")),
        _line(_label("payment_phone"),
              saved.get("payment_phone", ""),
              hint=msg.get("form.hint.payment_phone")),
        _line(_label("transaction_id"), ""),  # per-order, never prefilled
    ]

    return "\n".join(contact) + "\n\n" + "\n".join(address_lines) + "\n\n" + "\n".join(payment)
