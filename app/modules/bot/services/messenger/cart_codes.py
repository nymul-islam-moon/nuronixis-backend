"""Cart commands typed with a product code or name, and "remove <name>" — no AI call.

    P104           the product with code 104
    P1042 3        three of its option 2 (an option code: the product code and the option's number)
    P104 10        ten of it (a product with no options)
    P104 1kg       its 1kg variant, quantity 1
    P104 1kg 2     two of them
    P104 1kg 0     remove it from the cart
    [P104] 1kg 2   the same, copied from a list with its brackets
    [P104] Miniket Rice 1kg (2)    the same, copied from a cart line (the code with the name, the quantity in brackets)
    Miniket Rice 1kg 2 / Sugar 3   the same with the product's name instead of its code (quantity at the end)
    P104 3 / Miniket Rice 0        a product with options: changes the one option of it that is in the cart
    remove P104 [1kg]              removes it by its code
    104, #104      the older way: the same, but a bare number is a code only right after a list was shown
    remove rice    removes the one cart item whose name has "rice" in it

An add or a new quantity is turned into the existing `Product name (qty)` line, so stock, pre-order
and price rules stay in one place. Removals and the "which option?" question are answered here, and
every reply names the product."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm.attributes import flag_modified

from app.modules.bot.messages import msg
from app.modules.bot.services.ai import command_gate
from app.modules.catalog.services import variant_service

from .cart import _format_wishlist_summary, _get_cart, _save_cart
from .formatting import format_currency

PENDING_MINUTES = 30


@dataclass
class Resolution:
    reply: str | None = None      # answer the customer now
    rewrite: str | None = None    # continue as this `Product name (qty)` line


def _norm(text: str) -> str:
    return (text or "").strip().translate(command_gate._BANGLA_DIGITS).lower()


def _option_label(v) -> str:
    return ", ".join((v.variant_attrs or {}).values()) or v.product_name


def _price(v) -> str:
    return f"৳{format_currency(v.discount_price if v.discount_price else v.price)}"


def _options_text(variants: list, code: int | None = None) -> str:
    def name(v):
        oc = variant_service.option_code(code, v.option_no) if code and v.option_no else None
        return f"P{oc} {_option_label(v)}" if oc else _option_label(v)
    return "\n".join(f"{i}) {name(v)} - {_price(v)}" for i, v in enumerate(variants, 1))


def _set_pending(db, session_row, pending: dict | None) -> None:
    if session_row is None:
        return
    ctx = dict(session_row.session_context or {})
    if pending is None:
        if "pending_variant" not in ctx:
            return
        ctx.pop("pending_variant")
    else:
        ctx["pending_variant"] = pending
    session_row.session_context = ctx or None
    flag_modified(session_row, "session_context")
    db.commit()


def _pick(variants: list, answer: str, allow_number: bool = True):
    """The variant an answer names: an option number, the full option label, or one of its values."""
    a = _norm(answer)
    if not a:
        return None
    if allow_number and a.isdigit():
        i = int(a)
        return variants[i - 1] if 1 <= i <= len(variants) else None
    matches = [v for v in variants
               if a == _norm(_option_label(v)) or a in [_norm(x) for x in (v.variant_attrs or {}).values()]]
    if len(matches) == 1:
        return matches[0]
    words = a.replace(",", " ").split()
    matches = [v for v in variants
               if all(w in [_norm(x) for x in (v.variant_attrs or {}).values()] for w in words)]
    return matches[0] if len(matches) == 1 else None


def _rest_of_cart(cart: list[dict]) -> str:
    if not cart:
        return msg.get("cart.empty_after_remove")
    return msg.get("cart.remaining", count=len(cart), summary=_format_wishlist_summary(cart))


def _remove(db, session_row, psid, page_id, item: dict, typed: str | None = None) -> str:
    cart = [c for c in _get_cart(session_row) if c.get("id") != item.get("id")]
    _save_cart(db, session_row, cart, psid=psid, page_id=page_id)
    key = "cart.removed_by_name" if typed else "cart.removed_named"
    return msg.get(key, product=item.get("product_name"), typed=typed or "", rest=_rest_of_cart(cart))


def _apply(db, session_row, psid, page_id, variant, qty: int) -> Resolution:
    if qty == 0:
        item = next((c for c in _get_cart(session_row) if c.get("id") == str(variant.id)), None)
        if item is None:
            return Resolution(reply=msg.get("cart.not_in_cart_named", product=variant.product_name))
        return Resolution(reply=_remove(db, session_row, psid, page_id, item))
    return Resolution(rewrite=f"{variant.product_name} ({qty})")


def _remove_by_name(db, session_row, psid, page_id, typed: str) -> Resolution | None:
    words = _norm(typed).replace(",", " ").split()
    cart = _get_cart(session_row)
    hits = [c for c in cart if words and all(w in _norm(c.get("product_name") or "") for w in words)]
    if not hits:
        return None
    if len(hits) == 1:
        return Resolution(reply=_remove(db, session_row, psid, page_id, hits[0], typed=typed))
    options = "\n".join(f"{c['product_name']} (0)" for c in hits)
    return Resolution(reply=msg.get("cart.remove_which", typed=typed, options=options))


def resolve(db, page, session_row, text: str) -> Resolution | None:
    """None when the message is none of these commands (it then goes on as before)."""
    psid = getattr(session_row, "psid", None)
    ctx = (session_row.session_context if session_row is not None else None) or {}

    pending = ctx.get("pending_variant")
    if pending:
        _set_pending(db, session_row, None)
        try:
            fresh = datetime.utcnow() - datetime.fromisoformat(pending["at"]) < timedelta(minutes=PENDING_MINUTES)
        except (KeyError, ValueError):
            fresh = False
        if fresh:
            variants = variant_service.sellable_variants(db, page.id, pending["group_key"])
            chosen = _pick(variants, text)
            if chosen is not None:
                return _apply(db, session_row, psid, page.id, chosen, int(pending.get("qty") or 1))

    typed = command_gate.parse_remove_by_name(text)
    if typed and session_row is not None:
        by_code = command_gate.parse_code_command(typed) if command_gate.has_p_prefix(typed) else None
        if by_code is not None:                              # `remove P104` / `remove P104 1kg` / `remove P1042`
            named = variant_service.resolve_code(db, page.id, by_code[0])
            if named is not None and named[1] is not None:
                return _apply_option(db, session_row, psid, page.id, named[1], 0)
            key = named[0] if named else None
            return _for_group(db, page, session_row, psid, key, _without_name(db, page, key, by_code[1]), 0,
                              full=by_code[1])
        return _remove_by_name(db, session_row, psid, page.id, typed)

    parsed = command_gate.parse_code_command(text)
    if parsed is None:
        return _by_name(db, page, session_row, psid, text)
    code, option, qty = parsed
    prefixed = command_gate.has_p_prefix(text)
    if option is None and qty is None and not prefixed and not (session_row is not None and session_row.last_search_results):
        return None                      # a bare number is a code only right after a list; `P104` always is
    if prefixed and qty is None and option is not None and option.isdigit():
        option, qty = None, int(option)  # `P104 10`: ten of it (an option is a word like 1kg, or answered by number)
    named = variant_service.resolve_code(db, page.id, code)
    if named is None:
        return None
    key, chosen = named
    if chosen is not None:                 # `P1042 3`: the option code names the option; what follows is the quantity
        if qty is None and option is not None:
            qty = int(option) if option.isdigit() else None
        return _apply_option(db, session_row, psid, page.id, chosen, 1 if qty is None else qty)
    return _for_group(db, page, session_row, psid, key, _without_name(db, page, key, option), qty, full=option)


def _apply_option(db, session_row, psid, page_id, variant, qty: int) -> Resolution | None:
    """An option named by its code: it must still be sellable (live, not on hold)."""
    sellable = {v.id for v in variant_service.sellable_variants(db, page_id, variant.group_key)}
    if variant.id not in sellable:
        return Resolution(reply=msg.get("cart.not_in_cart_named", product=variant.product_name)) if qty == 0 else None
    return _apply(db, session_row, psid or "", page_id, variant, qty)


def _without_name(db, page, key, option: str | None) -> str | None:
    """`P104 Miniket Rice 1kg`: the product's name after its code is dropped, leaving the option ("1kg")."""
    if not option or not key:
        return option
    named = variant_service.group_named_at_start(db, page.id, option)
    return named[1] if named is not None and named[0] == key else option


def _by_name(db, page, session_row, psid, text: str) -> Resolution | None:
    """`Miniket Rice 1kg 2` / `Sugar 3`: the same as the code, typed with the product's name. Only when the
    message starts with one of the Page's product names and ends with a quantity; anything else goes on as before."""
    shaped = command_gate.parse_name_command(text)
    if shaped is None:
        return None
    body, qty = shaped
    named = variant_service.group_named_at_start(db, page.id, body)
    if named is None:
        return None
    key, option = named
    return _for_group(db, page, session_row, psid, key, option, qty, full=body)


def _code(db, page, key) -> int | None:
    return variant_service.codes_for(db, page.id, [key]).get(key)


def _for_group(db, page, session_row, psid, key, option, qty, full: str | None = None) -> Resolution | None:
    """Add `qty` of the product `key` (its variant named by `option`), or ask which option. `full` is the name as
    typed: a variant's exact full name picks it at once."""
    variants = variant_service.sellable_variants(db, page.id, key) if key else []
    if not variants:
        return None
    psid = psid or ""
    exact = [v for v in variants if full and _norm(v.product_name) == _norm(full)]
    if len(exact) == 1:
        return _apply(db, session_row, psid, page.id, exact[0], 1 if qty is None else qty)

    if len(variants) == 1:
        if option is not None and qty is None and option.isdigit():
            option, qty = None, int(option)   # `102 3`: three of the plain product
        elif option is not None and _pick(variants, option, allow_number=False) is None:
            return None
        return _apply(db, session_row, psid, page.id, variants[0], 1 if qty is None else qty)

    base = variants[0].base_name or variants[0].product_name
    if option is None and qty is not None:
        cart_ids = {c.get("id") for c in _get_cart(session_row)}
        in_cart = [v for v in variants if str(v.id) in cart_ids]
        if len(in_cart) == 1:                    # `P104 3` / `Miniket Rice 0`: the one option already in the cart
            return _apply(db, session_row, psid, page.id, in_cart[0], qty)
        if qty == 0 and not in_cart:
            return Resolution(reply=msg.get("cart.not_in_cart_named", product=base))
    if option is None:
        _set_pending(db, session_row, {"group_key": key, "qty": 1 if qty is None else qty,
                                       "at": datetime.utcnow().isoformat()})
        return Resolution(reply=msg.get("variant.ask", product=base, options=_options_text(variants, _code(db, page, key))))
    chosen = _pick(variants, option)
    if chosen is None:
        _set_pending(db, session_row, {"group_key": key, "qty": 1 if qty is None else qty,
                                       "at": datetime.utcnow().isoformat()})
        return Resolution(reply=msg.get("variant.ask_again", product=base, options=_options_text(variants, _code(db, page, key))))
    return _apply(db, session_row, psid, page.id, chosen, 1 if qty is None else qty)
