"""S6.M5 — render a downloadable PDF invoice for a Purchase.

Pure-Python via reportlab (no system deps required inside the container).
Callers pass a Purchase id; this module resolves the linked Page + SKU row
(via each SKU repo) and returns raw PDF bytes to the router, which serves
them with a matching Content-Disposition.
"""
import io
import uuid
import logging
from datetime import datetime
from typing import Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
)

from app import models
from app.modules.billing.repositories import (
    purchase_repo, server_tier_repo, product_pack_repo, message_pack_repo,
)
from app.modules.pages.services import page_service

logger = logging.getLogger(__name__)

_ISSUER_NAME = "CueBee"
_ISSUER_TAGLINE = "Facebook shop automation for merchants"


def _fmt_bdt(cents: int) -> str:
    return f"BDT {cents / 100:,.2f}"


def _fmt_dt(dt: Optional[datetime]) -> str:
    return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else "-"


def _resolve_sku_display(db: Session, purchase: models.Purchase) -> Tuple[str, str]:
    """Return (sku_display_name, sku_code) for the purchase's SKU. Falls back
    gracefully if the SKU row was deleted after the purchase."""
    if purchase.sku_type == "server_access":
        row = server_tier_repo.get_by_id(db, purchase.sku_ref_id)
    elif purchase.sku_type == "product_pack":
        row = product_pack_repo.get_by_id(db, purchase.sku_ref_id)
    elif purchase.sku_type == "message_pack":
        row = message_pack_repo.get_by_id(db, purchase.sku_ref_id)
    else:
        row = None
    if row is None:
        return (f"{purchase.sku_type} (deleted SKU)", "-")
    return (row.display_name, row.code)


def _granted_line(purchase: models.Purchase) -> str:
    parts = []
    if purchase.granted_server_days:
        parts.append(f"{purchase.granted_server_days} days of server access")
    if purchase.granted_product_slots:
        parts.append(f"{purchase.granted_product_slots} product slots")
    if purchase.granted_messages:
        parts.append(f"{purchase.granted_messages:,} messages")
    return ", ".join(parts) if parts else "-"


def _get_purchase_for_page(db: Session, page_id: uuid.UUID,
                           purchase_id: uuid.UUID) -> models.Purchase:
    purchase = purchase_repo.get_for_page(db, page_id, purchase_id)
    if purchase is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Purchase not found for this page")
    return purchase


def render_invoice_pdf(db: Session, page_id: uuid.UUID,
                       purchase_id: uuid.UUID) -> Tuple[bytes, str]:
    """Build a PDF invoice for (page_id, purchase_id). Returns (pdf_bytes, filename)."""
    page = page_service.get_page_or_404(db, page_id)
    purchase = _get_purchase_for_page(db, page_id, purchase_id)
    sku_display, sku_code = _resolve_sku_display(db, purchase)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=18 * mm, bottomMargin=18 * mm,
        title=f"Invoice {purchase.id}",
        author=_ISSUER_NAME,
    )

    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=20,
                        textColor=colors.HexColor("#111827"), spaceAfter=2)
    small = ParagraphStyle("small", parent=styles["Normal"], fontSize=9,
                           textColor=colors.HexColor("#6b7280"))
    label = ParagraphStyle("label", parent=styles["Normal"], fontSize=9,
                           textColor=colors.HexColor("#6b7280"))
    value = ParagraphStyle("value", parent=styles["Normal"], fontSize=11,
                           textColor=colors.HexColor("#111827"))
    footer_style = ParagraphStyle("footer", parent=styles["Normal"], fontSize=8,
                                  textColor=colors.HexColor("#9ca3af"), alignment=1)

    story = []

    # Header
    header_tbl = Table([[
        [Paragraph(f"<b>{_ISSUER_NAME}</b>", h1),
         Paragraph(_ISSUER_TAGLINE, small)],
        [Paragraph("<b>INVOICE</b>", ParagraphStyle(
            "inv", parent=styles["Heading2"], fontSize=16, alignment=2,
            textColor=colors.HexColor("#111827"))),
         Paragraph(f"# {str(purchase.id)[:8].upper()}", ParagraphStyle(
             "invn", parent=styles["Normal"], fontSize=9,
             textColor=colors.HexColor("#6b7280"), alignment=2))],
    ]], colWidths=[100 * mm, 74 * mm])
    header_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(header_tbl)
    story.append(Spacer(1, 8 * mm))

    # Meta / bill-to two-column block
    page_display = page.page_name or page.page_username or str(page.id)
    meta_tbl = Table([
        [Paragraph("Invoice date", label),
         Paragraph("Bill to", label)],
        [Paragraph(_fmt_dt(purchase.created_at), value),
         Paragraph(f"<b>{page_display}</b>", value)],
        [Paragraph("Purchase ID", label),
         Paragraph(f"Page ID: {page.id}", small)],
        [Paragraph(str(purchase.id), small), ""],
    ], colWidths=[87 * mm, 87 * mm])
    meta_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 8 * mm))

    # Line-item table
    line_rows = [
        ["Item", "Details", "Amount"],
        [
            Paragraph(f"<b>{sku_display}</b><br/>"
                      f"<font color='#6b7280' size=8>{purchase.sku_type} · {sku_code}</font>",
                      value),
            Paragraph(_granted_line(purchase), value),
            Paragraph(_fmt_bdt(purchase.amount_paid_cents), value),
        ],
    ]
    items_tbl = Table(line_rows, colWidths=[70 * mm, 70 * mm, 34 * mm])
    items_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#374151")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 9),
        ("ALIGN", (2, 0), (2, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.HexColor("#e5e7eb")),
        ("LINEBELOW", (0, 1), (-1, 1), 0.5, colors.HexColor("#e5e7eb")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(items_tbl)
    story.append(Spacer(1, 4 * mm))

    # Totals
    totals_tbl = Table([
        ["Total", _fmt_bdt(purchase.amount_paid_cents)],
    ], colWidths=[140 * mm, 34 * mm])
    totals_tbl.setStyle(TableStyle([
        ("ALIGN", (0, 0), (0, 0), "RIGHT"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 11),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#111827")),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(totals_tbl)
    story.append(Spacer(1, 8 * mm))

    # Payment block
    payment_rows = [
        [Paragraph("Payment method", label),
         Paragraph(purchase.payment_method.replace("_", " ").title(), value)],
    ]
    if purchase.payment_ref:
        payment_rows.append([Paragraph("Reference", label),
                             Paragraph(purchase.payment_ref, value)])
    if purchase.payment_note:
        payment_rows.append([Paragraph("Note", label),
                             Paragraph(purchase.payment_note, value)])
    payment_tbl = Table(payment_rows, colWidths=[40 * mm, 134 * mm])
    payment_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(payment_tbl)
    story.append(Spacer(1, 14 * mm))

    story.append(Paragraph(
        f"Generated {_fmt_dt(datetime.utcnow())} · This is a system-generated "
        f"invoice and does not require a signature.",
        footer_style,
    ))

    doc.build(story)
    pdf_bytes = buf.getvalue()
    buf.close()

    filename = f"invoice-{str(purchase.id)[:8]}-{purchase.created_at.strftime('%Y%m%d')}.pdf"
    logger.info(f"[INVOICE] generated pdf for purchase={purchase.id} "
                f"page={page_id} size={len(pdf_bytes)}B")
    return pdf_bytes, filename
