"""Product variants: one row per sellable variant, grouped under a shared base name.

A variant's row is named "Base (value, value)", the values in the admin's attribute order, so product
names stay unique per Page and the search and the cart keep working on plain rows."""
import uuid

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import models
from app.core.http_errors import bad_request
from app.modules.catalog.repositories import product_code_repo, product_repo, product_lookup_repo
from app.modules.catalog.services import attribute_service

MAX_VARIANTS = 30
MAX_VALUE_CHARS = 40


def group_key(base_name: str) -> str:
    return product_lookup_repo.name_key(base_name)


def clean_attrs(db: Session, attrs: dict | None) -> dict:
    """{attribute key: value}, only active attributes, values trimmed, in the admin's attribute order."""
    attrs = attrs or {}
    active = attribute_service.list_active(db)
    known = {a.key for a in active}
    for key in attrs:
        if key not in known:
            raise bad_request(f"Unknown attribute '{key}'.")
    out: dict = {}
    for a in active:
        if a.key not in attrs:
            continue
        value = str(attrs[a.key] or "").strip()
        if not value:
            continue
        if len(value) > MAX_VALUE_CHARS:
            raise bad_request(f"A {a.name} value can have at most {MAX_VALUE_CHARS} characters.")
        out[a.key] = value
    return out


def label(attrs: dict) -> str:
    return ", ".join(attrs.values())


def display_name(base_name: str, attrs: dict) -> str:
    return f"{base_name} ({label(attrs)})" if attrs else base_name


def plan_variants(db: Session, base_name: str, variants: list[dict]) -> list[dict]:
    """Validate the variants of a new upload; returns [{"name", "attrs", ...the row's own fields}]."""
    if not variants:
        raise bad_request("Add at least one variant.")
    if len(variants) > MAX_VARIANTS:
        raise bad_request(f"A product can have at most {MAX_VARIANTS} variants.")
    planned, seen = [], set()
    for v in variants:
        attrs = clean_attrs(db, v.get("attrs"))
        if not attrs:
            raise bad_request("Every variant needs at least one attribute value, like a size or a colour.")
        name = display_name(base_name, attrs)
        key = name.lower()
        if key in seen:
            raise bad_request(f"The variant '{label(attrs)}' is listed twice.")
        seen.add(key)
        planned.append({**v, "attrs": attrs, "name": name})
    return planned


def ensure_code(db: Session, page_id: uuid.UUID, key: str) -> int:
    """The Page's short code for this product group, allocated on first use and never reused. Its options get
    their numbers too (P101 -> P1011, P1012, ...)."""
    row = product_code_repo.get_for_group(db, page_id, key)
    if row is None:
        row = product_code_repo.add(db, page_id, key, product_code_repo.next_code(db, page_id))
    number_options(db, page_id, key, row)
    return row.code


def number_options(db: Session, page_id: uuid.UUID, key: str, code_row=None) -> None:
    """Give each new option of a product the next number (oldest first). Numbers are never reused, so a code a
    customer once saw never points at another option."""
    db.flush()                                    # new rows of this call (autoflush is off)
    row = code_row or product_code_repo.get_for_group(db, page_id, key)
    if row is None:
        return
    for p in product_repo.unnumbered_options(db, page_id, key):
        row.last_option = (row.last_option or 0) + 1
        p.option_no = row.last_option
    db.flush()


def option_code(code: int | None, option_no: int | None) -> int | None:
    """P101 + option 2 -> 1012."""
    if code is None:
        return None
    return int(f"{code}{option_no}") if option_no else code


def resolve_code(db: Session, page_id: uuid.UUID, number: int) -> tuple[str, models.Product | None] | None:
    """What a typed code names: (group_key, None) for a product code (P101), (group_key, the option) for an
    option code (P1012); None when it names nothing. Product codes never start with another code, so at most one
    product code can start a typed number."""
    exact = product_code_repo.get_by_code(db, page_id, number)
    if exact is not None:
        return exact.group_key, None
    digits = str(number)
    for cut in range(len(digits) - 1, 2, -1):
        head, tail = digits[:cut], digits[cut:]
        if tail.startswith("0"):
            continue
        row = product_code_repo.get_by_code(db, page_id, int(head))
        if row is not None:
            option = product_repo.get_by_option(db, page_id, row.group_key, int(tail))
            return (row.group_key, option) if option is not None else None
    return None


def codes_for(db: Session, page_id: uuid.UUID, keys: list[str]) -> dict[str, int]:
    return product_code_repo.codes_for_groups(db, page_id, list({k for k in keys if k}))


def codes_for_products(db: Session, page_id: uuid.UUID, product_ids) -> dict[str, int]:
    """{product id: its code}: the option code for an option (P1012), else the product's code (P101).
    A product without a code (an older row without a group) is left out."""
    info = product_repo.option_info_for_ids(db, page_id, [str(p) for p in product_ids if p])
    codes = codes_for(db, page_id, [k for k, _ in info.values() if k])
    return {pid: option_code(codes[key], no) for pid, (key, no) in info.items() if key in codes}


def cart_details(db: Session, page_id: uuid.UUID, product_ids) -> dict[str, dict]:
    """{product id: {"code": 1012, "option": ""}} for cart lines: the code a customer types for exactly this line,
    and the option values when the code alone does not name the option (an older product without numbers)."""
    ids = [str(p) for p in product_ids if p]
    info = product_repo.option_info_for_ids(db, page_id, ids)
    codes = codes_for_products(db, page_id, ids)
    rows = {str(r.id): r for r in product_lookup_repo.get_sellable_by_ids(db, page_id, ids)}
    return {pid: {"code": code,
                  "option": "" if info.get(pid, (None, None))[1] or pid not in rows else label(rows[pid].variant_attrs or {})}
            for pid, code in codes.items()}


# The CSV columns that are product fields; every other column with values must be an attribute.
STANDARD_CSV_COLUMNS = ("product_name", "post_link", "category", "description", "price", "discount_price", "stock")


def attribute_columns(db: Session, header: list[str], rows: list[dict]) -> dict[str, str]:
    """{CSV column: attribute key} for the attribute columns of a file.

    A column matches an attribute by its key or its name ("Pack Size", "pack size" and "pack_size" are the same).
    A column that is completely empty is ignored. A column with values that is not an attribute, or whose
    attribute the super admin switched off or deleted, stops the upload with a clear message, before anything
    is imported (silently ignoring it would turn the product's variants into "duplicate" rows)."""
    by_key = {a.key: a for a in attribute_service.list_all_types(db)}
    mapping: dict[str, str] = {}
    unknown: list[str] = []
    switched_off: list[str] = []
    for col in header:
        if not col or col in STANDARD_CSV_COLUMNS:
            continue
        a = by_key.get(attribute_service.slugify(col))
        if a is not None and a.is_active:
            mapping[col] = a.key
            continue
        if not any((r.get(col) or "").strip() for r in rows):
            continue                                   # an empty extra column does no harm
        (switched_off if a is not None else unknown).append(a.name if a is not None else col)
    if unknown or switched_off:
        problems = []
        if unknown:
            problems.append(f"{'these columns are' if len(unknown) > 1 else 'this column is'} not an attribute in the "
                            f"system: {', '.join(unknown)}")
        if switched_off:
            problems.append(f"{'these attributes are' if len(switched_off) > 1 else 'this attribute is'} switched off: "
                            f"{', '.join(switched_off)}")
        usable = [a.name for a in attribute_service.list_active(db)]
        raise bad_request(
            "The file cannot be imported: " + "; ".join(problems) + ". Ask the super admin to add or switch on "
            "the attribute in Attributes, or remove the column and upload again. Attributes you can use now: "
            + (", ".join(usable) if usable else "none yet") + ".")
    return mapping


def plan_csv_rows(db: Session, page_id: uuid.UUID, rows: list[dict]) -> tuple[list[dict], list[dict], int]:
    """Turn parsed CSV rows into product rows; rows with the same product name become variants of one product.

    Each input row has `_row_num`, `product_name` (the base name) and `attrs` ({attribute key: typed value}).
    Returns (accepted rows ready for the import job, rejected [{row, product_name, reasons}], new product groups).
    A group either has attribute values on every row (variants) or is a single plain row."""
    from app.modules.catalog.services import product_service

    rejected: list[dict] = []

    def reject(row: dict, reason: str) -> None:
        rejected.append({"row": row["_row_num"], "product_name": row["product_name"] or None, "reasons": [reason]})

    groups: dict[str, list[dict]] = {}
    for row in rows:
        try:
            attrs = clean_attrs(db, row.get("attrs"))
        except HTTPException as exc:
            reject(row, str(exc.detail))
            continue
        groups.setdefault(group_key(row["product_name"]), []).append({**row, "attrs": attrs})

    candidates: list[dict] = []
    for key, members in groups.items():
        base = members[0]["product_name"]
        if any(m["attrs"] for m in members):
            for m in members:
                if not m["attrs"]:
                    reject(m, "This product has variants, so every row needs at least one attribute value")
        else:
            for m in members[1:]:
                reject(m, f"Duplicate of row {members[0]['_row_num']} in this file (product names must be unique)")
            members = members[:1]
        for m in members:
            if m["attrs"] or m is members[0]:
                candidates.append({**m, "base_name": base, "group_key": key,
                                   "product_name": display_name(base, m["attrs"])})

    taken = product_service.existing_product_names(db, page_id, [c["product_name"] for c in candidates])
    seen: dict[str, int] = {}
    accepted: list[dict] = []
    per_group: dict[str, int] = {}
    for c in sorted(candidates, key=lambda c: c["_row_num"]):
        name_key = product_service.name_key(c["product_name"])
        if name_key in taken:
            reject(c, f'A product named "{c["product_name"]}" already exists on this page')
        elif name_key in seen:
            reject(c, f"Duplicate of row {seen[name_key]} in this file (product names must be unique)")
        elif (not c["attrs"] and product_service.group_exists(db, page_id, c["group_key"])):
            reject(c, f'A product named "{c["base_name"]}" already exists on this page')
        else:
            used = per_group.get(c["group_key"], 0) + product_service.variant_count(db, page_id, c["group_key"])
            if used >= MAX_VARIANTS:
                reject(c, f"A product can have at most {MAX_VARIANTS} variants")
                continue
            per_group[c["group_key"]] = per_group.get(c["group_key"], 0) + 1
            seen[name_key] = c["_row_num"]
            accepted.append(c)

    new_groups = len({a["group_key"] for a in accepted
                      if not product_service.group_exists(db, page_id, a["group_key"])})
    rejected.sort(key=lambda item: item["row"])
    return accepted, rejected, new_groups


def review_groups(db: Session) -> list[dict]:
    """Products awaiting review, one entry per product group (a plain product is a group of one).

    [{page_id, group_key, base_name, code, items: [Product, ...]}], newest activity first."""
    groups: dict[tuple, dict] = {}
    for p in product_repo.list_submitted(db):
        key = p.group_key or f"id:{p.id}"
        g = groups.setdefault((p.page_id, key), {"page_id": p.page_id, "group_key": key,
                                                 "base_name": p.base_name or p.product_name, "items": []})
        g["items"].append(p)
    out = list(groups.values())
    for g in out:
        g["items"].sort(key=lambda p: p.created_at)
        g["code"] = next(iter(codes_for(db, g["page_id"], [g["group_key"]]).values()), None)
    return out


def submitted_variants(db: Session, page_id: uuid.UUID, group_key: str) -> list:
    """The rows of a product group that are awaiting review (a single plain product is addressed as `id:<id>`)."""
    if group_key.startswith("id:"):
        try:
            row = product_repo.get_by_id_for_page(db, uuid.UUID(group_key[3:]), page_id)
        except ValueError:
            return []
        return [row] if row is not None and row.review_status == "submitted" else []
    return product_repo.submitted_in_group(db, page_id, group_key)


def _effective_price(p) -> float:
    return float(p.discount_price if p.discount_price else (p.price or 0))


def group_for_display(db: Session, page_id: uuid.UUID, products: list[dict]) -> list[dict]:
    """Collapse search hits into one entry per product group, in the order the hits first appear.

    Each entry: {code, group_key, product_name (the base name), post_link, min_price, max_price,
    variants: [{id, name, attrs, price, discount_price, stock}]}. Only sellable variants are listed, so a
    held variant stays hidden. A hit without a group (older rows) is its own entry with code None."""
    rows = {str(r.id): r for r in product_lookup_repo.get_sellable_by_ids(db, page_id, [str(p.get("id") or "") for p in products])}
    keys = list(dict.fromkeys(r.group_key for r in rows.values() if r.group_key))
    members: dict[str, list] = {}
    for r in product_lookup_repo.sellable_in_groups(db, page_id, keys):
        members.setdefault(r.group_key, []).append(r)
    codes = codes_for(db, page_id, keys)

    out: list[dict] = []
    seen: set[str] = set()
    for hit in products:
        row = rows.get(str(hit.get("id") or ""))
        key = row.group_key if row is not None else None
        if key is None:
            out.append({"code": None, "group_key": None, "product_name": hit["product_name"],
                        "post_link": hit.get("post_link"),
                        "min_price": _hit_price(hit), "max_price": _hit_price(hit),
                        "variants": [{"id": hit.get("id"), "name": hit["product_name"], "attrs": {},
                                      "price": hit.get("price"), "discount_price": hit.get("discount_price"),
                                      "stock": hit.get("stock") or 0}]})
            continue
        if key in seen:
            continue
        seen.add(key)
        group = members.get(key) or [row]
        prices = [_effective_price(m) for m in group]
        out.append({"code": codes.get(key), "group_key": key, "product_name": row.base_name or row.product_name,
                    "post_link": group[0].post_link, "min_price": min(prices), "max_price": max(prices),
                    "variants": [{"id": str(m.id), "name": m.product_name, "attrs": m.variant_attrs or {},
                                  "code": option_code(codes.get(key), m.option_no) if m.option_no else None,
                                  "price": float(m.price) if m.price is not None else None,
                                  "discount_price": float(m.discount_price) if m.discount_price is not None else None,
                                  "stock": m.stock or 0} for m in group]})
    return out


def _hit_price(hit: dict) -> float:
    return float(hit.get("discount_price") or hit.get("price") or 0)


def group_key_for_code(db: Session, page_id: uuid.UUID, code: int) -> str | None:
    row = product_code_repo.get_by_code(db, page_id, code)
    return row.group_key if row is not None else None


def group_named_at_start(db: Session, page_id: uuid.UUID, text: str) -> tuple[str, str | None] | None:
    """(group_key, the rest of the text) when `text` starts with a sellable product's name (case and spacing
    ignored, whole words), the longest name winning; else None. `Miniket Rice 1kg` -> (key, "1kg")."""
    norm = lambda s: " ".join((s or "").lower().split())      # noqa: E731
    t = norm(text)
    best = None
    for key, name in product_lookup_repo.sellable_group_names(db, page_id):
        n = norm(name)
        if n and (t == n or t.startswith(n + " ")) and (best is None or len(n) > len(best[1])):
            best = (key, n)
    if best is None:
        return None
    rest = t[len(best[1]):].strip()
    return best[0], rest or None


def sellable_variants(db: Session, page_id: uuid.UUID, group_key: str) -> list:
    """The variants a customer can order from a product group (live, not on hold), in creation order."""
    return product_lookup_repo.sellable_in_groups(db, page_id, [group_key])
