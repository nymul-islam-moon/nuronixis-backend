"""Time-to-first-value (TTFV) metric — S3.M6.

Per page, TTFV = timestamp of the earliest product on that page minus the
page's created_at. Pages with no product yet contribute to the "still
onboarding" pool. We compute across all pages every request; N is small
(hundreds), so no caching yet.

No new columns added — everything is derived from existing timestamps.
"""
from __future__ import annotations

from datetime import timedelta
from sqlalchemy.orm import Session

from app.modules.pages.services import page_service
from app.modules.catalog.services import product_service


def _fmt_seconds(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86_400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86_400:.1f}d"


def compute_ttfv(db: Session) -> dict:
    pages = page_service.list_pages(db)
    page_ids = [p.id for p in pages]
    first_map = product_service.first_product_created_at_by_page(db, page_ids)

    ttfvs_seconds: list[float] = []
    per_page: list[dict] = []
    still_onboarding = 0
    for p in pages:
        first_at = first_map.get(p.id)
        if not p.created_at:
            continue
        if not first_at:
            still_onboarding += 1
            per_page.append({
                "page_id": str(p.id),
                "page_display": p.page_name or p.page_username,
                "created_at": p.created_at.isoformat() + "Z",
                "first_product_at": None,
                "ttfv_seconds": None,
                "ttfv_human": None,
            })
            continue
        delta: timedelta = first_at - p.created_at
        seconds = max(0.0, delta.total_seconds())
        ttfvs_seconds.append(seconds)
        per_page.append({
            "page_id": str(p.id),
            "page_display": p.page_name or p.page_username,
            "created_at": p.created_at.isoformat() + "Z",
            "first_product_at": first_at.isoformat() + "Z",
            "ttfv_seconds": seconds,
            "ttfv_human": _fmt_seconds(seconds),
        })

    activated = len(ttfvs_seconds)
    total_pages = len(pages)
    activation_rate = round(activated / total_pages, 3) if total_pages else 0.0

    def _median(xs: list[float]) -> float:
        if not xs:
            return 0.0
        s = sorted(xs)
        mid = len(s) // 2
        return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2

    median_seconds = _median(ttfvs_seconds)
    mean_seconds = sum(ttfvs_seconds) / activated if activated else 0.0

    # Newest-onboarded first, then still-onboarding at the bottom.
    per_page.sort(key=lambda r: (r["ttfv_seconds"] is None, -(r["ttfv_seconds"] or 0)))

    return {
        "total_pages": total_pages,
        "activated_pages": activated,
        "still_onboarding": still_onboarding,
        "activation_rate": activation_rate,
        "median_ttfv_seconds": median_seconds,
        "median_ttfv_human": _fmt_seconds(median_seconds) if activated else "—",
        "mean_ttfv_seconds": mean_seconds,
        "mean_ttfv_human": _fmt_seconds(mean_seconds) if activated else "—",
        "per_page": per_page,
    }
