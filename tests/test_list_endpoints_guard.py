"""Guard rail: list endpoints use the shared paging helpers (app/core/list_query.py), not their own offset/limit.

A router that declares `offset`/`limit` query parameters itself skips the max limit, the search term and the
sort allow-list. New lists must take `params: ListParams = Depends(list_params)`. A real exception goes in
ALLOWED with the reason; keep it short.
"""
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
OWN_PAGING = re.compile(r"\boffset\s*:\s*int\b")

ALLOWED = {
    "modules/admin/routers/notification_routes.py": "bell and notification pages: server-side q/offset/limit with their own shape",
    "modules/billing/routers/admin_bundle_pack.py": "plan catalog: a handful of packs, own search plus sort/active filters",
    "modules/bot/routers/webhook.py": "Meta webhook event log for support, not a screen table",
    "modules/catalog/routers/page_products.py": "legacy route shadowed by page_live_products; not used by any screen",
    "modules/catalog/routers/page_product_upload.py": "legacy /uploads list kept for API callers; screens use /uploads/queue",
}


def test_routers_page_with_the_shared_helpers():
    offenders = []
    for path in sorted((APP / "modules").rglob("routers/*.py")):
        rel = str(path.relative_to(APP))
        if rel in ALLOWED:
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if OWN_PAGING.search(line):
                offenders.append(f"{rel}:{number}: {line.strip()}")
    assert not offenders, (
        "Use `params: ListParams = Depends(list_params)` and `paginate()` (app/core/list_query.py) instead of "
        "your own offset/limit:\n" + "\n".join(offenders)
    )


def test_allowed_exceptions_still_exist_and_still_need_the_exemption():
    for rel in ALLOWED:
        path = APP / rel
        assert path.exists(), f"{rel} is gone: remove it from ALLOWED"
        assert OWN_PAGING.search(path.read_text()), f"{rel} no longer pages by itself: remove it from ALLOWED"
