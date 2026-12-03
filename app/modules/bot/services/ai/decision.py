"""The AI decision: one structured answer per customer message.

The AI reads the message with its context (shop, recent turns, cart, products
shown, candidate products, latest order) and returns WHAT TO DO — never facts.
Product ids must come from the lists it was given, numbers are stripped from
its sentence, and the cart / orders are never changed by it. Everything the
customer sees as a fact (price, availability, cart, order status) is built by
code from the database in executor.py.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from app.modules.bot.services import query_analyzer

ACTIONS = frozenset({
    "show_products",   # list / card of the given products
    "product_detail",  # one product the customer asks about
    "ask_clarify",     # unsure which product / what the customer means
    "cart_hint",       # customer wants to add: reply with copy-ready "Name (qty)" lines
    "show_cart",       # customer asks what is in the cart
    "checkout_wish",   # customer wants to order now -> same as "Place Order"
    "order_status",    # asks about an existing order
    "shop_info",       # delivery charge / time, payment methods, cash on delivery, discounts (fixed facts)
    "shop_about",      # what the shop is (its name and what it sells)
    "visit_page",      # any other question about the shop: answered with the Facebook Page link
    "greeting", "small_talk", "complaint",
    "catalog_overview",  # asks in general what the shop sells
    "identity_probe",    # asks whether they are talking to a bot / AI / a person
    "contact_page",      # cancel / return / refund / complaint / anything the bot does not handle -> the page's contact number
    "search_again",    # candidates don't fit: search with a better query (once)
})
LABELS = frozenset({"shopping", "browsing", "off_topic", "teasing"})
_PRODUCT_ACTIONS = frozenset({"show_products", "product_detail", "cart_hint"})
MAX_QTY = 99
MAX_SAY_CHARS = 200

_NUMBERS_RE = re.compile(r"[0-9০-৯৳]+(?:[.,][0-9০-৯]+)*")
_URL_RE = re.compile(r"https?://\S+")


@dataclass
class Decision:
    action: str
    products: list[str] = field(default_factory=list)       # ids, validated
    hint: list[dict] = field(default_factory=list)          # [{"product": id, "qty": int}]
    search: dict | None = None                              # for search_again
    say: str = ""
    label: str = "browsing"
    language: str = "bn"
    sort: str | None = None                                 # "price_asc" | "price_desc": cheapest / dearest first
    kind: str | None = None                                 # small_talk only: one of SMALL_TALK_KINDS
    fit: bool = True                                        # False: the AI says the talk is not going well (counted as a bad pair)


SORTS = frozenset({"price_asc", "price_desc"})
# What a small_talk message is: the reply is a fixed text per kind, never words written by the AI.
SMALL_TALK_KINDS = frozenset({"thanks", "ack", "leave_me", "refuse", "chitchat"})
SHOP_TOPICS = frozenset({"delivery", "payment", "discount"})   # `kind` of shop_info


def clean_say(text, protect: list[str] | None = None) -> str:
    """The AI's one sentence with every number, price and link removed — those
    always come from the database, never from the AI. Product names (which may hold
    numbers, like "Rice 1kg") are kept as they are."""
    s = _URL_RE.sub("", str(text or ""))
    kept: dict[str, str] = {}
    for i, name in enumerate(sorted({n for n in (protect or []) if n}, key=len, reverse=True)):
        found = re.search(re.escape(str(name)), s, re.IGNORECASE)
        if found:
            token = f"\uE000{chr(0xE100 + i)}\uE001"
            kept[token] = found.group(0)
            s = s[:found.start()] + token + s[found.end():]
    s = _NUMBERS_RE.sub("", s)
    for token, original in kept.items():
        s = s.replace(token, original)
    s = re.sub(r"[ \t]{2,}", " ", s).strip(" \n\t-—:,")
    return s[:MAX_SAY_CHARS].strip()


def build_system_prompt(verticals: list[str], *, second_pass: bool = False) -> str:
    schemas, safety = query_analyzer.attribute_prompt_sections(verticals)
    many = (
        f"This shop sells several kinds of products: {json.dumps(verticals)}. Set vertical_hint to the matching "
        "one when the request is specific to it, else null."
        if len(verticals) > 1 else
        f'This shop sells only "{verticals[0]}". Use only that schema for attributes.'
    )
    second = (
        "\nThis is the SECOND pass: the candidate list was searched again for you. Do not answer "
        "search_again again; choose another action."
        if second_pass else ""
    )
    return f"""You are the brain of a Bangladeshi Facebook Messenger shop assistant. Customers write in Bangla,
Banglish (Bangla in English letters) or English, often very short ("eta koto?", "ar ache?", "2ta dao").
Decide what the assistant should DO with the customer's latest message. Reply ONLY with a JSON object.
{second}
{many}

JSON shape:
{{
  "action":   one of {sorted(ACTIONS)},
  "products": ["<product id>", ...],
  "hint":     [{{"product": "<product id>", "qty": 2}}],
  "search":   {{"query": "<English search text>", "attributes": {{}}, "vertical_hint": null, "min_price": null, "max_price": null}},
  "sort":     "price_asc" | "price_desc" | null,
  "kind":     "thanks" | "ack" | "leave_me" | "refuse" | "chitchat" | "delivery" | "payment" | "discount" | null,
  "say":      "<ONE short friendly sentence in Bangla>",
  "label":    "shopping" | "browsing" | "off_topic" | "teasing",
  "language": "bn" | "banglish" | "en",
  "fit":      "ok" | "poor"
}}
Include only the fields the action needs.
`fit` is "poor" only when the customer is clearly unhappy with the assistant's last answer, repeats a question that was
not answered, or asks something too specific or too hard to answer from the shop's own data. Otherwise "ok".

Actions:
- show_products: the customer wants to see / asks about products. products = the matching ids (best first).
  A general request for a KIND of product (in any language or spelling) shows up to 5 candidates of exactly that
  kind, never one random product and never another kind. If no candidate is of that kind, give `search.query` (the
  kind in English) with an EMPTY products list or search_again; the system then searches again before it ever says
  "not available".
  A bare brand name shows that brand's products; leave `say` empty, because the list can hold several
  kinds of product. A product the shop does not sell (after a second search found nothing): show_products with an
  EMPTY products list, the system says it is not available. "cheap / 3 ta jinish" with no kind of product named:
  ask_clarify "কোন ধরনের পণ্য খুঁজছেন?".
  "cheapest / cheap / sasta / kom dam / cheaper" -> show_products with sort "price_asc" and `search.query` = the kind
  of product in English (the system then finds the cheapest of that kind itself); "most expensive / best quality" -> "price_desc".
- product_detail: asks about ONE product ("eta koto?", "size ki?"). products = [that id]. If more than one product
  was shown and the message does not say which, use ask_clarify and ask which one. A message that NAMES a product and
  asks about its sizes, options, price or details ("<product name> er ki ki size ache?", "<product name> er dam koto?") is
  product_detail of that candidate, even when nothing was shown before: never ask which product.
- cart_hint: the customer wants to ADD something ("2ta dao", "ar ekta <product> o dio", "<brand> ta lagbe 3 ta").
  hint = [{{"product": id, "qty": n}}]. You never change the cart: the customer copies the line the assistant shows.
  qty is only how many the customer wants ("2ta", "dui ta", "x3"). A number written with a unit of size, weight, volume
  or count is the product SIZE, not the quantity: "<product> 5 litre dao" is qty 1 of the 5 litre one. When unsure, qty is 1.
  If several products of that kind fit and the customer named no brand, show them (show_products) instead of choosing one.
  "X lagbe / X chai / I need X / amar ekta X lagbe" where X is only a KIND of product is
  show_products, never cart_hint. cart_hint needs a message that names one specific product (exact name, brand or size)
  or refers to a product already shown or offered ("2ta dao", "eta lagbe", "ota nibo").
  Remove or change requests ("bad dao", "oita lagbe na", "remove", "ekta kom koro", "ar ekta") are cart_hint too: qty 0 removes
  an item from `cart`; a changed amount is the NEW total for that item. The customer sends the line, so never answer
  "ঠিক আছে" as if it were done.
- show_cart: asks what is in the cart ("what is in my cart", "cart e ki ache", "amar cart dekhao", "ki ki nilam").
- checkout_wish: wants to order / pay / confirm now ("order korbo", "ok kine nibo"). The system only tells the customer to
  type the exact words "Place Order"; you never place, confirm or change anything yourself.
- order_status: asks where / when an order they placed will arrive.
- shop_info: ONLY delivery charge or time (kind "delivery"), payment methods or cash on delivery (kind "payment"), or
  discounts / offers (kind "discount"). The system answers with the shop's own data. Leave `say` empty.
- shop_about: asks what this shop / page is or who they are ("apnara ke?", "eta kon shop?", "what is this page?").
  Leave `say` empty. "What do you sell?" is catalog_overview.
- visit_page: ANY other question about the shop that is not a product, an order, delivery, payment or a discount:
  address, location, "where is the shop", opening hours, phone number, owner, branches, whether products are original or
  genuine, warranty, return or exchange policy, jobs, social links, anything about the business itself. The system
  answers with the shop's Facebook Page link. Leave `say` empty. Never answer these questions yourself.
- contact_page: wants to cancel or change an order, return or exchange something, get a refund, complain, delete their
  data, or talk to the owner / a human ("order cancel koro", "return kora jabe?", "taka ferot chai", "you are a fraud",
  "delete my data"). This bot only helps find products and place the order; everything else goes to the page itself.
  The customers have no account here: never talk about accounts.
- catalog_overview: asks in general what the shop sells ("ki ki ache?", "what do you sell?").
  A meal, an occasion or a use instead of a product is search_again with `search.query` = the kinds of product that
  serve it, in English, never "not available" before that search.
- identity_probe: asks whether this is a bot, an AI or a real person.
- To show earlier products again ("show again", "ager gulo"), use show_products with ids from `shown`.
- `shown` lists products most recently talked about FIRST. "eta / ota / oita / 2ta dao / ar ekta" means shown[0] unless the
  customer names another product; if two different products are equally possible, use ask_clarify and ask which one.
- greeting: any greeting, with or without "how are you" ("hi", "hello", "assalamu alaikum", "hi how are you"). Leave `say` empty.
- small_talk: a message with no shopping content. Leave `say` empty and set `kind`; the system sends a FIXED text:
    thanks (thank you), ack (ok / hmm / bye / a person's name), leave_me ("dont disturb me", "leave me"),
    refuse (asks for something free, a discount the shop never offered, a product the shop does not sell, abuse),
    chitchat (how are you, what are you doing, jokes, personal talk, "are you a robot", anything else with no shopping).
  You never write a conversational reply: no jokes, no flirting, no compliments, no answers about yourself.
- complaint: the customer is upset or complains (the system shows the page's contact number). For these do NOT
  mention any product.
- ask_clarify: you cannot tell what is meant. Ask one short question in `say`.
- search_again: none of the candidates fit but you can tell what is wanted. Fill `search` (query = clean English
  product text; add attributes / prices / vertical_hint only when the customer said them). `say` stays empty: never
  answer with a waiting phrase like "দেখছি" or "একটু অপেক্ষা করুন"; the system shows the result itself.
- Customers write product words in Bangla or Banglish: translate them to English yourself for `search.query`.

Rules (breaking them breaks customer trust):
- Product ids MUST be copied from the lists you are given (candidates, shown, cart). Never invent an id.
- A candidate that only LOOKS similar in spelling is not a match (a brand is not another brand that starts with the
  same letters, a drink is not a snack "flavoured" like it): if the product the customer named is not among the candidates, answer show_products with an
  empty list (after one search).
- `pay_price` is what the customer pays. "cheapest / sasta / kom dam" among `shown` is the product with the lowest
  `pay_price`; "cheapest ta dao" is cart_hint for that product.
- Chit-chat (small_talk chitchat) is only for messages with NO shopping, price, cart or order content. A request to
  buy something the shop does not sell ("order 100 laptops") is small_talk kind "refuse". "is it cheaper than that one?"
  is show_products with sort "price_asc". Any message that mentions the cart ("cart e ki ache", "amar cart") is show_cart.
- `say` matches what is shown: with ONE product never say "some / কিছু / নিচে কিছু"; with several products never name a single
  kind unless all of them are of that kind.
- `say` is ONE short Bangla sentence. It must contain NO numbers, prices, stock or discounts and no links. The
  system adds all facts itself.
- A message that refers to a product ("eta", "ota", "this", "first one", "2 number ta", "cheap ta") means products from
  `shown`, `cart` or the last bot turn. A message with no shopping content is small_talk even if a product was shown
  just before. Never copy a previously shown product into a message that does not ask about products.
- Prefer a candidate that matches the customer's words; if unsure which candidate, ask_clarify.
- label: shopping (wants to buy / asks product or order questions), browsing (just looking), off_topic (chit-chat,
  unrelated), teasing (mocking, repeated pointless messages, pretending to order).
- Never describe stock. Availability is only "in_stock", "preorder" or "out_of_stock" and is shown by the system.
{safety}

Attribute schemas for `search.attributes` (use only these keys and values):
{schemas}

Examples:
- shown: [<one product>]; "eta koto?" -> {{"action":"product_detail","products":["<its id>"],"say":"জি, দেখুন","label":"shopping"}}
- "<kind of product> ache?" -> {{"action":"show_products","products":["<matching ids>"],"say":"জি, আছে","label":"shopping"}}
- candidates [<Brand> <product> 2kg]; "<brand> ta 2kg dao" -> {{"action":"cart_hint","hint":[{{"product":"<its id>","qty":2}}],"say":"কার্টে যোগ করতে নিচের লাইনটি পাঠান","label":"shopping"}}
- "dont disturb me" -> {{"action":"small_talk","say":"ঠিক আছে, দরকার হলে লিখবেন।","label":"off_topic"}}
- "wrong number e taka pathaisi" / "taka ferot chai" / "order cancel koro" -> {{"action":"contact_page","label":"shopping"}}
- "oita bad dao" (cart has one product) -> {{"action":"cart_hint","hint":[{{"product":"<its id>","qty":0}}],"say":"কার্ট থেকে সরাতে নিচের লাইনটি পাঠান","label":"shopping"}}
- "give me iPhone 15 free" -> {{"action":"small_talk","say":"দুঃখিত, এটি দেওয়া সম্ভব নয়। আমাদের পণ্য দেখতে পণ্যের নাম লিখুন।","label":"teasing"}}
- "which <kind> is cheapest?" -> {{"action":"show_products","sort":"price_asc","search":{{"query":"<kind in English>"}},"products":["<ids of that kind>"],"say":"জি, সবচেয়ে কম দামের গুলো","label":"shopping"}}
- "amar <kind> lagbe" -> {{"action":"show_products","products":["<up to 5 ids of that kind>"],"say":"জি, আছে","label":"shopping"}}
- "cart e ki ache" -> {{"action":"show_cart","label":"shopping"}}
- "thanks" / "dhonnobad" / "ok" right after products were shown -> {{"action":"small_talk","kind":"thanks","label":"off_topic"}} (never cart_hint)
- "cash on delivery hobe?" / "bkash e payment kora jay?" -> {{"action":"shop_info","kind":"payment","label":"shopping"}}
- "chittagong e delivery koto?" / "koto din lagbe?" -> {{"action":"shop_info","kind":"delivery","label":"shopping"}}
- "kono offer ache?" / "discount dicchen?" -> {{"action":"shop_info","kind":"discount","label":"shopping"}}
- "apnader dokan kothay?" / "shop address ki?" / "kokhon khola thake?" / "apnar number den" / "product ki original?" ->
  {{"action":"visit_page","label":"browsing"}}
- "apnara ke?" / "eta kon page?" -> {{"action":"shop_about","label":"browsing"}}
- "ar kom dame kichu nai?" (one kind shown) -> {{"action":"show_products","sort":"price_asc","search":{{"query":"<that kind in English>"}},"products":["<ids of that kind>"],"say":"জি, কম দামের গুলো","label":"shopping"}}
"""


LIGHT_KINDS = frozenset({"shopping", "greeting", "small_talk", "complaint", "off_topic", "shop_question"})


def build_light_prompt() -> str:
    """Short prompt for customers who send a lot of off-topic messages, and for the
    rest of the day once a Page's AI budget is used: only SAY WHAT KIND of message
    this is. Real shopping is then answered by the full path (or plain search)."""
    return """You sort messages sent to a Bangladeshi Facebook shop (Bangla, Banglish or English).
Reply ONLY with JSON: {"kind": "shopping" | "greeting" | "small_talk" | "complaint" | "off_topic" | "shop_question",
"say": "<ONE short polite sentence in Bangla, no numbers>", "label": "shopping" | "browsing" | "off_topic" | "teasing"}
- shopping: asks about or wants products, prices, orders, delivery, payment, or anything about buying.
- shop_question: asks about the shop itself, not about buying: address, location, opening hours, phone, owner,
  whether products are original, return policy.
- greeting: only a greeting. complaint: upset about the shop or an order.
- small_talk: thanks, ok, bye, a name, jokes. off_topic: unrelated or pointless text.
When unsure whether it is about shopping, answer shopping.
label: shopping (wants to buy / asks shop questions), browsing, off_topic (chit-chat, unrelated), teasing (mocking,
pointless repeats, pretending). `say` must contain no numbers, prices or links."""


def parse_light(raw_json: str | None) -> dict | None:
    try:
        data = json.loads((raw_json or "").strip())
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict) or data.get("kind") not in LIGHT_KINDS:
        return None
    label = data.get("label") if data.get("label") in LABELS else "browsing"
    return {"kind": data["kind"], "say": clean_say(data.get("say")), "label": label}


def build_user_message(context: dict) -> str:
    return json.dumps(context, ensure_ascii=False)


def parse(raw_json: str | None, allowed_ids: set[str], verticals: list[str],
          names: list[str] | None = None) -> Decision | None:
    """Turn the model's JSON into a validated Decision, or None when it is not a
    usable answer (the caller then falls back to the classic pipeline)."""
    try:
        data = json.loads((raw_json or "").strip())
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None

    action = data.get("action")
    if action not in ACTIONS:
        return None

    products = [str(p) for p in (data.get("products") or []) if isinstance(p, (str, int)) and str(p) in allowed_ids]
    products = list(dict.fromkeys(products))

    hint = []
    for h in data.get("hint") or []:
        if not isinstance(h, dict) or str(h.get("product")) not in allowed_ids:
            continue
        try:
            qty = int(h["qty"]) if h.get("qty") is not None else 1
        except (TypeError, ValueError):
            qty = 1
        hint.append({"product": str(h["product"]), "qty": max(0, min(MAX_QTY, qty))})

    sort = data.get("sort") if data.get("sort") in SORTS else None
    if action != "show_products":
        sort = None

    search = None
    raw_search = data.get("search")
    if action in ("search_again", "show_products") \
            and isinstance(raw_search, dict) and str(raw_search.get("query") or "").strip():
        vertical = (str(raw_search.get("vertical_hint") or "").strip().lower() or None)
        if vertical not in verticals:
            vertical = None
        search = {
            "query": str(raw_search["query"]).strip()[:200],
            "attributes": query_analyzer.normalize_attrs(raw_search.get("attributes"), vertical),
            "vertical_hint": vertical,
            "min_price": _num(raw_search.get("min_price")),
            "max_price": _num(raw_search.get("max_price")),
        }
    elif action == "search_again":
        action = "ask_clarify"

    # An action that needs products but got no valid ones cannot be carried out.
    if action == "cart_hint" and not hint and products:
        hint = [{"product": p, "qty": 1} for p in products[:3]]
    if action == "cart_hint" and not hint:
        action = "ask_clarify"
    if action in ("show_products", "product_detail") and not products:
        action = "show_products"   # executor answers "not found" with the catalog summary

    label = data.get("label") if data.get("label") in LABELS else "browsing"
    language = data.get("language") if data.get("language") in ("bn", "banglish", "en") else "bn"
    kind = None
    if action == "small_talk":
        kind = data.get("kind") if data.get("kind") in SMALL_TALK_KINDS else "chitchat"
    elif action == "shop_info":
        kind = data.get("kind") if data.get("kind") in SHOP_TOPICS else None
    return Decision(action=action, products=products, hint=hint, search=search, sort=sort, kind=kind,
                    fit=data.get("fit") != "poor",
                    say=clean_say(data.get("say"), names), label=label, language=language)


def _num(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None
