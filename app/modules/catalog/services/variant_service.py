"""Product variants: one row per sellable variant, grouped under a shared base name.

A variant's row is named "Base (value, value)", the values in the admin's attribute order, so product
names stay unique per Page and the search and the cart keep working on plain rows."""
import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.modules.catalog.repositories import product_code_repo, product_repo
from app.modules.catalog.services import attribute_service

MAX_VARIANTS = 30
MAX_VALUE_CHARS = 40


def _bad(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def group_key(base_name: str) -> str:
    return product_repo.name_key(base_name)


def clean_attrs(db: Session, attrs: dict | None) -> dict:
    """{attribute key: value}, only active attributes, values trimmed, in the admin's attribute order."""
    attrs = attrs or {}
    active = attribute_service.list_active(db)
    known = {a.key for a in active}
    for key in attrs:
        if key not in known:
            raise _bad(f"Unknown attribute '{key}'.")
    out: dict = {}
    for a in active:
        if a.key not in attrs:
            continue
        value = str(attrs[a.key] or "").strip()
        if not value:
            continue
        if len(value) > MAX_VALUE_CHARS:
            raise _bad(f"A {a.name} value can have at most {MAX_VALUE_CHARS} characters.")
        out[a.key] = value
    return out


def label(attrs: dict) -> str:
    return ", ".join(attrs.values())


def display_name(base_name: str, attrs: dict) -> str:
    return f"{base_name} ({label(attrs)})" if attrs else base_name


def plan_variants(db: Session, base_name: str, variants: list[dict]) -> list[dict]:
    """Validate the variants of a new upload; returns [{"name", "attrs", ...the row's own fields}]."""
    if not variants:
        raise _bad("Add at least one variant.")
    if len(variants) > MAX_VARIANTS:
        raise _bad(f"A product can have at most {MAX_VARIANTS} variants.")
    planned, seen = [], set()
    for v in variants:
        attrs = clean_attrs(db, v.get("attrs"))
        if not attrs:
            raise _bad("Every variant needs at least one attribute value, like a size or a colour.")
        name = display_name(base_name, attrs)
        key = name.lower()
        if key in seen:
            raise _bad(f"The variant '{label(attrs)}' is listed twice.")
        seen.add(key)
        planned.append({**v, "attrs": attrs, "name": name})
    return planned


def ensure_code(db: Session, page_id: uuid.UUID, key: str) -> int:
    """The Page's short code for this product group, allocated on first use and never reused."""
    row = product_code_repo.get_for_group(db, page_id, key)
    if row is None:
        row = product_code_repo.add(db, page_id, key, product_code_repo.next_code(db, page_id))
    return row.code


def codes_for(db: Session, page_id: uuid.UUID, keys: list[str]) -> dict[str, int]:
    return product_code_repo.codes_for_groups(db, page_id, list({k for k in keys if k}))
