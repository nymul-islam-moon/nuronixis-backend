"""Answer rules: which products answer a customer's request, chosen by code from the products' profiles.

The request comes from the question understanding (bot.services.ai.understand). Every rule works on the Page's
own products only and knows no product, brand or shop. At most MAX products, one per product (its variants are
shown together by the reply).

    product   that product + up to 4 cheaper products of the same kind (closest price first);
              not sold -> nothing found, up to 4 of the kind the customer asked for
    kind      the products of those kinds, best match first; a parent kind (tea in a tea shop) -> one per kind
    group     one product per kind inside the group, best match first
    eat       ready-to-eat food (no drinks), one per kind
    drink     drinks, one per kind
    meal      ready-to-eat food for that meal (needs-cooking food only when none is ready to eat), one per kind
    brand     the brand's products, one per kind
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.core import cache
from app.modules.catalog.repositories import product_profile_repo
from app.modules.catalog.services import product_service
from app.modules.catalog.services.search.adaptive import search as adaptive_search

MAX = 5
MAX_CHEAPER = 4


@dataclass
class Plan:
    mode: str
    products: list[dict] = field(default_factory=list)     # search-result dicts, best first
    found: dict | None = None                              # type product: the product asked for
    missing: str | None = None                             # type product: the name asked for, not sold


def _price(row) -> float:
    p = row.discount_price if row.discount_price not in (None, 0) else row.price
    return float(p or 0)


def _profile(row) -> dict:
    return (row.enriched_metadata or {}).get("profile") or {}


def _serialize(row) -> dict:
    return {"id": str(row.id), "product_name": row.product_name, "category": row.category, "price": row.price,
            "discount_price": row.discount_price, "stock": row.stock, "post_link": row.post_link,
            "relevance_score": None, "match_layer": "profile"}


def _one_row_per_product(rows) -> list:
    """One row per product (its cheapest variant), in the order first seen."""
    best: dict[str, object] = {}
    for r in rows:
        key = r.group_key or str(r.id)
        if key not in best or _price(r) < _price(best[key]):
            best[key] = r
    return list(best.values())


def query_vector(page_id, text: str) -> list[float] | None:
    """The message's embedding (cached per Page), or None. Called off the event loop by the caller."""
    if not text:
        return None
    vec = cache.get_cached_embedding(str(page_id), text, None)
    if vec is None:
        try:
            vec = adaptive_search.embed_query(text)
        except Exception:  # noqa: BLE001 — ranking falls back to the product count order
            return None
        cache.set_cached_embedding(str(page_id), text, vec, None)
    return vec


def _rank(db, rows, vec: list[float] | None) -> list:
    """One row per product, best match first; within that, a product whose name says its own kind ("Harpic
    Toilet Cleaner" for kind "toilet cleaner") comes before an accessory saved under the same kind."""
    rows = _one_row_per_product(rows)
    if vec and len(rows) >= 2:
        scores = product_profile_repo.similarity(db, [r.id for r in rows], vec)
        rows = sorted(rows, key=lambda r: -scores.get(str(r.id), 0.0))
    return sorted(rows, key=lambda r: not names_its_kind(r))      # stable: the match order stays inside


def _stem(word: str) -> str:
    """Plural to singular only ("chips" -> "chip"): "cleaner" and "cleaning" stay different words."""
    for end in ("es", "s"):
        if word.endswith(end) and len(word) - len(end) >= 3 and not word.endswith("ss"):
            return word[: -len(end)]
    return word


def names_its_kind(row) -> bool:
    kind = {_stem(w) for w in _words(_profile(row).get("kind") or "")}
    return bool(kind) and kind <= {_stem(w) for w in _words(row.product_name)}


def main_kinds_first(rows, preferred: list[str] | None = None, *, size_first: bool = False) -> list:
    """The same products, ordered so a one-per-kind pick shows the shop's main kinds: first the kinds in the
    order the question understanding listed them, then the kinds with more products (with size_first, the kinds
    with more products come first). Within a kind the order given (best match first) is kept."""
    order = {k: i for i, k in enumerate(preferred or [])}
    size: dict[str, int] = {}
    for r in rows:
        k = _profile(r).get("kind") or r.product_name
        size[k] = size.get(k, 0) + 1
    def key(r):
        k = _profile(r).get("kind") or r.product_name
        return (-size[k], order.get(k, len(order))) if size_first else (order.get(k, len(order)), -size[k])
    return sorted(rows, key=key)                       # sorted() is stable: the best match stays first per kind


def _without_broad_kinds(rows, kinds: list[str]) -> list:
    """"toilet cleaning" -> [toilet cleaner, cleaner]: the broader kind (the parent of another kind asked) would
    bring every cleaner. Keep the products of the narrower kinds when there are at least two of them."""
    asked = set(kinds)
    broad = {_profile(r).get("parent_kind") for r in rows
             if _profile(r).get("kind") in asked and _profile(r).get("parent_kind") != _profile(r).get("kind")}
    narrow = asked - broad
    if not broad & asked or not narrow:
        return rows
    kept = [r for r in rows if _profile(r).get("kind") in narrow or _profile(r).get("parent_kind") in narrow]
    return kept if len(kept) >= 2 else rows


def purpose_word(kind: str) -> str:
    """What a kind is for: its name without the last word ("dishwashing bar" -> "dishwashing", "toilet cleaner"
    -> "toilet"); a one-word kind is itself ("detergent"). Kinds with one purpose share it."""
    words = (kind or "").lower().split()
    return " ".join(words[:-1]) if len(words) > 1 else (words[0] if words else "")


def one_per_use(rows, n: int = MAX) -> list:
    """A family ("cleaning products"): one product per purpose (toilet, floor, dishes, clothes…), read from the
    profiles' `uses` and the kind's purpose word, so two narrow kinds with one purpose ("dishwashing bar",
    "dishwashing liquid") take one place. A use most products share ("cleaning") says nothing and is ignored.
    The rest is filled one per kind."""
    uses_of = {id(r): set(_profile(r).get("uses") or []) for r in rows}
    count: dict[str, int] = {}
    for u in uses_of.values():
        for x in u:
            count[x] = count.get(x, 0) + 1
    common = {x for x, c in count.items() if c > max(2, len(rows) // 2)}
    seen_uses: set[str] = set()
    seen_kinds: set[str] = set()
    out = []
    for r in rows:
        kind = _profile(r).get("kind") or r.product_name
        uses = (uses_of[id(r)] - common) | {"purpose:" + purpose_word(kind)}
        if uses & seen_uses or kind in seen_kinds:
            continue
        out.append(r)
        seen_uses |= uses
        seen_kinds.add(kind)
        if len(out) == n:
            return out
    for r in one_per_kind(rows, len(rows)):              # fill: kinds not shown yet
        if len(out) == n:
            break
        if r not in out and (_profile(r).get("kind") or r.product_name) not in seen_kinds:
            out.append(r)
            seen_kinds.add(_profile(r).get("kind") or r.product_name)
    return out


def one_per_kind(rows, n: int = MAX) -> list:
    seen, out = set(), []
    for r in rows:
        kind = _profile(r).get("kind") or r.product_name
        if kind not in seen:
            seen.add(kind)
            out.append(r)
        if len(out) == n:
            break
    return out


def _sorted(rows, sort: str | None) -> list:
    if sort == "price_asc":
        return sorted(rows, key=_price)
    if sort == "price_desc":
        return sorted(rows, key=_price, reverse=True)
    return rows


_WORD = re.compile(r"[a-z0-9ঀ-৿]+")


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower().replace("-", " ")) if len(w) >= 2 and not w.isdigit()}


def name_matches(asked: str, product_name: str) -> bool:
    """The customer's product words are (mostly) in the product's name: "coca cola" ~ "Coca-Cola 250ml"."""
    want, have = _words(asked), _words(product_name)
    if not want:
        return False
    return len(want & have) / len(want) >= 0.6


def describes_kind(asked: str, rows) -> bool:
    """Every word the customer asked with is part of these products' own description (kind, parent kind, group,
    uses, search words): "cooking oil" describes the shop's oils, "Fanta" names a product it does not have."""
    vocab: set[str] = set()
    for r in rows:
        p = _profile(r)
        for name in ("kind", "parent_kind", "group", "kind_banglish"):
            vocab |= _words(p.get(name) or "")
        for name in ("uses", "search_terms"):
            for term in p.get(name) or []:
                vocab |= _words(term)
    want = _words(asked)
    return bool(want) and want <= vocab


def _exact(db, page_id, req: dict, text: str, candidates: list[dict], vec) -> Plan:
    asked = req.get("product") or text
    found_row = None
    for c in candidates:                      # the regular search, best first
        if name_matches(asked, c.get("product_name") or ""):
            rows = product_service.sellable_by_ids(db, page_id, [str(c["id"])])
            if rows:
                found_row = rows[0]
                break
    if found_row is None:
        kinds = req.get("kinds") or []
        rows = product_profile_repo.products_by_profile(db, page_id, kinds=kinds) if kinds else []
        if rows and describes_kind(asked, rows):         # "cooking oil": a kind, not a missing product
            ranked = _rank(db, rows, vec)
            return Plan("kind", [_serialize(r) for r in ranked[:MAX]])
        alts = _rank(db, rows, vec)
        return Plan("product", [_serialize(r) for r in alts[:MAX_CHEAPER]], missing=asked)
    kind = _profile(found_row).get("kind")
    ceiling = _price(found_row)
    same_kind = product_profile_repo.products_by_profile(db, page_id, kinds=[kind]) if kind else []
    own = found_row.group_key or str(found_row.id)
    cheaper = [r for r in _one_row_per_product(same_kind)
               if (r.group_key or str(r.id)) != own and _price(r) < ceiling]
    cheaper.sort(key=_price, reverse=True)               # the closest price first
    return Plan("product", [_serialize(found_row)] + [_serialize(r) for r in cheaper[:MAX_CHEAPER]],
                found=_serialize(found_row))


def answer(db, page_id, req: dict, text: str, candidates: list[dict] | None = None,
           vec: list[float] | None = None) -> Plan | None:
    """The products for a request, or None when the request type has no rule (the AI flow answers it).
    `vec` is the message's embedding (query_vector), used to rank; without it the database order is kept."""
    t = req.get("type")
    prices = {"max_price": req.get("max_price"), "min_price": req.get("min_price")}
    if t == "product":
        return _exact(db, page_id, req, text, candidates or [], vec)
    if t == "kind":
        kinds = req.get("kinds") or []
        if not kinds:
            return Plan("kind")                             # a kind the shop does not sell
        rows = _rank(db, product_profile_repo.products_by_profile(db, page_id, kinds=kinds, **prices), vec)
        rows = _without_broad_kinds(rows, kinds)
        distinct = {_profile(r).get("kind") for r in rows}
        asked_parent = all(k not in distinct for k in kinds)    # "tea" in a tea shop: green, black, herbal…
        picked = (one_per_kind(main_kinds_first(rows, kinds)) if asked_parent and len(distinct) > 1
                  else main_kinds_first(rows, kinds)[:MAX])
        return Plan("kind", [_serialize(r) for r in _sorted(picked, req.get("sort"))])
    if t == "group":
        groups = [req["group"]] if req.get("group") else []
        kinds = req.get("kinds") or []
        if not groups and not kinds:
            return Plan("group")
        rows = product_profile_repo.products_by_profile(db, page_id, groups=groups or None,
                                                        kinds=kinds or None, **prices)
        if not rows and groups and kinds:                # the AI's kinds were outside the group: the group alone
            rows = product_profile_repo.products_by_profile(db, page_id, groups=groups, **prices)
        picked = one_per_use(main_kinds_first(_rank(db, rows, vec), kinds, size_first=True))
        return Plan("group", [_serialize(r) for r in _sorted(picked, req.get("sort"))])
    if t in ("eat", "drink"):
        states = ["ready_to_eat"] if t == "eat" else ["drink"]
        rows = product_profile_repo.products_by_profile(db, page_id, food_states=states, **prices)
        picked = one_per_kind(main_kinds_first(_rank(db, rows, vec), req.get("kinds")))
        return Plan(t, [_serialize(r) for r in _sorted(picked, req.get("sort"))])
    if t == "meal":
        meal = req.get("meal")
        if not meal:
            return None
        rows = product_profile_repo.products_by_profile(db, page_id, food_states=["ready_to_eat"], meals=[meal], **prices)
        if not rows:
            rows = product_profile_repo.products_by_profile(db, page_id, food_states=["needs_cooking"], meals=[meal],
                                                            **prices)
        return Plan("meal", [_serialize(r) for r in one_per_kind(main_kinds_first(_rank(db, rows, vec), req.get("kinds")))])
    if t == "brand":
        if not req.get("brand"):
            return None
        rows = product_profile_repo.products_by_profile(db, page_id, brand=req["brand"], **prices)
        if len(_one_row_per_product(rows)) == 1:          # the brand is one product ("Coca-Cola"): answer it as
            only = rows[0]                                # that product, with cheaper ones of its kind
            return _exact(db, page_id, {"product": only.product_name, "kinds": [_profile(only).get("kind")]},
                          text, [{"id": str(only.id), "product_name": only.product_name}], vec)
        picked = one_per_kind(main_kinds_first(_rank(db, rows, vec), req.get("kinds")))
        return Plan("brand", [_serialize(r) for r in _sorted(picked, req.get("sort"))])
    return None
