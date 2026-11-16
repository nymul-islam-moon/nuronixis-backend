"""CSV product import: read the file, check every row and plan which become products or variants.

The router keeps the HTTP side (plan limits, the background job); this module only reads and judges rows.
Rows with the same product name become variants of one product (attribute columns, see variant_service).
"""
import csv
import io
import logging
from collections import Counter
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.modules.catalog.services.product_upload_validation import validate_product_upload

logger = logging.getLogger(__name__)

# Columns a CSV must have; a file without one of them can't import a single row.
CSV_REQUIRED_COLUMNS = ("product_name", "post_link", "stock")
MAX_REJECTED_RETURNED = 100


def _clean_reason(message: str) -> str:
    return message.replace("❌", "").strip()


def _log_kind(reason: str) -> str:
    # Reasons that embed a product name / row number are grouped for the log.
    if reason.startswith("A product named"):
        return "Product name already exists on this page"
    if reason.startswith("Duplicate of row"):
        return "Duplicate product name inside the file"
    return reason


def _top_reasons(reasons: list[str], n: int = 3) -> str:
    return "; ".join(f"{text} (x{count})" for text, count in Counter(_log_kind(r) for r in reasons).most_common(n))


@dataclass
class CsvPlan:
    rows: list          # rows ready for the import job
    rejected: list      # rows turned down before queueing: row number, product name, reasons
    parse_errors: list  # rows that could not be read as numbers: row number, message
    total_rows: int
    new_groups: int     # products that need a new plan slot (variants of an existing product need none)


def plan_import(db: Session, page_id, content: bytes) -> CsvPlan:
    """Parse and validate the file. Raises HTTP 400 when nothing can be imported."""
    # utf-8-sig: Excel writes a byte-order mark that would otherwise glue
    # itself to the first header ("\ufeffproduct_name") and fail every row.
    csv_reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    if not csv_reader.fieldnames:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV file is empty")
    csv_reader.fieldnames = [(name or "").strip().lower() for name in csv_reader.fieldnames]

    missing = [c for c in CSV_REQUIRED_COLUMNS if c not in csv_reader.fieldnames]
    if missing:
        logger.warning(
            "[CSV IMPORT] page=%s rejected the whole file: missing required column(s) %s (found: %s)",
            page_id, ", ".join(missing), ", ".join(csv_reader.fieldnames),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"CSV is missing required column(s): {', '.join(missing)}. "
                f"Columns found: {', '.join(n for n in csv_reader.fieldnames if n) or 'none'}. "
                f"Required: {', '.join(CSV_REQUIRED_COLUMNS)}."
            ),
        )

    from app.modules.catalog.services import variant_service
    raw_rows = list(csv_reader)
    attr_columns = variant_service.attribute_columns(db, csv_reader.fieldnames, raw_rows)   # {column: key}

    total_rows = 0
    rows: list[dict] = []
    parse_errors: list[dict] = []
    rejected: list[dict] = []
    for row_num, row in enumerate(raw_rows, start=2):
        total_rows += 1
        try:
            payload = {
                "product_name": (row.get("product_name") or "").strip(),
                "post_link": (row.get("post_link") or "").strip(),
                "category": (row.get("category") or "").strip() or None,
                "description": (row.get("description") or "").strip() or None,
                "price": float(row.get("price", 0)) if (row.get("price") or "").strip() else None,
                "discount_price": float(row.get("discount_price", 0)) if (row.get("discount_price") or "").strip() else None,
                "stock": int(row.get("stock", 0)) if (row.get("stock") or "").strip() else None,
            }
        except ValueError as e:
            parse_errors.append({"row": row_num, "message": f"Invalid data format: {e}"})
            continue
        # Same rules the worker applies — checked here so the owner hears
        # about bad rows now, with reasons, instead of "N failed" later.
        is_valid, errors = validate_product_upload(payload)
        if not is_valid:
            rejected.append({
                "row": row_num,
                "product_name": payload["product_name"] or None,
                "reasons": [_clean_reason(e.get("error", "")) for e in errors],
            })
            continue
        rows.append({**payload, "_row_num": row_num,
                     "attrs": {key: (row.get(col) or "").strip() for col, key in attr_columns.items()}})

    # Rows with the same product name become variants of one product. Names are unique per page
    # (uq_products_page_product_name): a re-uploaded file, or a repeated name inside this file,
    # is reported here with a clear reason instead of as a row-level database error in the job.
    rows, plan_rejected, new_groups = variant_service.plan_csv_rows(db, page_id, rows)
    rejected = sorted(rejected + plan_rejected, key=lambda item: item["row"])

    bad_reasons = [r for item in rejected for r in item["reasons"]] + [e["message"] for e in parse_errors]
    if bad_reasons:
        logger.warning(
            "[CSV IMPORT] page=%s %d of %d row(s) rejected before queueing — top reasons: %s",
            page_id, len(rejected) + len(parse_errors), total_rows, _top_reasons(bad_reasons),
        )

    if total_rows == 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The CSV has a header but no data rows.")

    if not rows:
        first = [f"Row {item['row']}: {'; '.join(item['reasons'])}" for item in rejected[:3]]
        first += [f"Row {e['row']}: {e['message']}" for e in parse_errors[:max(0, 3 - len(first))]]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"No row could be imported — {len(rejected) + len(parse_errors)} of {total_rows} rejected. "
                + " | ".join(first)
            ),
        )
    return CsvPlan(rows=rows, rejected=rejected, parse_errors=parse_errors, total_rows=total_rows, new_groups=new_groups)
