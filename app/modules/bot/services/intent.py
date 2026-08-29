"""Conversation-engine intent classification. messenger.py checks session
memory (try_resolve_followup) BEFORE any of this even runs; classify_intent()
itself is a cascade that only pays for a fuzzy-match query (stage -1), an
embedding call (stage 1), or an LLM call (stage 2) when the cheaper stage
before it misses.

    Stage -1  SEED TABLE        — pg_trgm fuzzy match against SeedPhrase (Table 1, static/hardcoded)
    Stage 0   EXACT CACHE       — normalized string equality against IntentCache (Table 2, free)
    Stage 1   EMBEDDING CACHE   — cosine similarity against cached non-product intents
    Stage 1.5 UNRECOGNIZED CACHE — exact match against UnrecognizedQuery (single-word garbage only)
    Stage 1.5b PRODUCT MATCH     — deterministic product-name match via search cascade (no LLM call);
                                   skips LLM if message matches a real product AND has no purchase language
    Stage 2   LLM CLASSIFY      — gpt-4o, result cached for next time (non-product only);
                                   single-word inputs get sentence-wrapped before this call only

Entry points used by messenger.py:
    try_resolve_followup(db, psid, page_id, text) -> dict | None   # checked FIRST, before classify_intent
    classify_intent(db, text) -> dict
    get_or_update_session(db, psid, page_id, intent) -> dict
    set_last_search_results(db, psid, page_id, products)

Entry points used by main.py:
    seed_static_phrases(db)                          # called once at FastAPI startup
    generate_business_description(db, customer_id)   # called from the upload job
"""
import os
import re
import json
from datetime import datetime, timedelta

from app.integrations.openai_client import (
    get_client,
    get_client_with_timeout,
    call_openai,
    CircuitOpenError,
)
from sqlalchemy.exc import IntegrityError

from app import models
from app.modules.bot.repositories import (
    conversation_session_repo,
    intent_cache_repo,
    seed_phrase_repo,
)
from app.modules.catalog.services.search import cascade as search

EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIM = 1536
EMBEDDING_CACHE_THRESHOLD = 0.85
SEED_FUZZY_THRESHOLD = 0.35   # NOT 0.75 (see startup log / test notes) — pg_trgm similarity
                              # on short strings punishes single-character edits heavily
                              # (e.g. similarity('hi','hii')==0.4, similarity('hello','helo')==0.57),
                              # so a 0.75 cutoff would never catch a real typo variant. 0.35 matches
                              # search.py's existing product-fuzzy threshold and was checked against
                              # all 17 seed phrases pairwise — the only cross-phrase collisions above
                              # it are either identical replies or two greeting replies (still correct
                              # intent either way).
SESSION_TIMEOUT = timedelta(minutes=30)

CACHE_ROW_CAP = 100_000

# Purchase language signals — used to distinguish order_intent from product_search
CACHE_CLEANUP_AGE_DAYS = 90
CACHE_CLEANUP_BATCH_SIZE = 500

VALID_INTENTS = {"greeting", "identity_probe", "business_info", "catalog_overview", "off_topic", "product_search",
                 "switch_to_english", "unrecognized", "order_intent", "cart_modify", "checkout_intent",
                 "complaint", "show_previous", "order_status_inquiry"}

# Follow-up resolution word lists (Part 2) — plain grammatical/referential function words,
# not product vocabulary, so a code-level check is appropriate here (like stopwords), unlike
# the SeedPhrase/IntentCache tables which hold real language/business content.
FOLLOWUP_CHEAP_WORDS = {"cheap", "cheaper", "cheapest", "সস্তা", "কম দামের", "budget"}
FOLLOWUP_EXPENSIVE_WORDS = {"expensive", "costly", "দামি", "ভালো মানের", "premium"}
FOLLOWUP_ORDINAL_WORDS = {
    "first one": 0, "প্রথমটা": 0, "প্রথম টা": 0,
    "second one": 1, "দ্বিতীয়টা": 1,
    "last one": -1, "শেষটা": -1,
}
FOLLOWUP_REFERENCE_WORDS = {"this one", "that one", "এটা", "ওটা", "এই একটা"}

# Table 1 — static, hardcoded, seeded at startup by seed_static_phrases(). Only
# "greeting"/"identity_probe" are seeded — business_info/off_topic/product_search
# are always business-specific or query-specific and never seeded here. Greeting
# replies are generic openers only; catalog_summary is appended separately
# at reply-time in messenger.py, same as before this table existed.
STATIC_SEED_PHRASES = [
    ("hi", "greeting", "হ্যালো!"),
    ("hello", "greeting", "হ্যালো!"),
    ("hey", "greeting", "হ্যালো!"),
    ("assalamualikum", "greeting", "ওয়ালাইকুম আসসালাম!"),
    ("salam", "greeting", "ওয়ালাইকুম আসসালাম!"),
    ("kemon achen", "greeting", "ভালো আছি, আপনি?"),
    ("কেমন আছেন", "greeting", "ভালো আছি, আপনি?"),
    ("কি খবর", "greeting", "ভালো আছি!"),
    ("good morning", "greeting", "গুড মর্নিং!"),
    ("good evening", "greeting", "গুড ইভনিং!"),
    ("is this a bot", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    ("are you a bot", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    ("ata ki bot", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    ("apni ki bot", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    ("is this ai", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    ("are you a real person", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    ("tumi ki manush", "identity_probe", "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"),
    # "switch_to_english" — matched via the SAME Stage -1 pg_trgm mechanism, never the LLM (see
    # classify_intent below). reply is always English since it's a confirmation of the switch itself.
    ("please talk in english", "switch_to_english", "Sure! I'll continue in English from now."),
    ("speak in english", "switch_to_english", "Sure! I'll continue in English from now."),
    ("can you speak english", "switch_to_english", "Sure! I'll continue in English from now."),
    ("english please", "switch_to_english", "Sure! I'll continue in English from now."),
    ("can't understand bangla", "switch_to_english", "Sure! I'll continue in English from now."),
    ("talk in english please", "switch_to_english", "Sure! I'll continue in English from now."),
    ("switch to english", "switch_to_english", "Sure! I'll continue in English from now."),
    ("reply in english", "switch_to_english", "Sure! I'll continue in English from now."),
]

# Light local cleanup for the (currently unreachable, kept for defensiveness —
# product_search rows are never written to IntentCache, see Stage 2 below)
# case where an embedding-cache hit's matched row turns out to be product_search:
# we still re-clean the CURRENT text rather than reuse the matched row's query.
FILLER_PATTERNS = [
    r"\bdo you have\b", r"\bare you selling\b", r"\bcan i get\b",
    r"\bi need\b", r"\bi want\b", r"\bis there\b", r"\bany\b",
    r"কি আছে", r"আছে কি", r"আছে\b",
]

INTENT_SYSTEM_PROMPT = """You are an intent classifier for a bilingual (Bangla + English + Banglish) Facebook
Messenger shop assistant. Classify the user's message into exactly one intent and return STRICT JSON with
these keys: intent, normalized_query, suggested_reply

- "greeting": hi/hello/kemon achen/assalamualikum/how are you and similar opener small talk.
- "identity_probe": the user is directly asking or implying whether they are talking to a bot, AI,
  automated system, or a real human (e.g. "is this a bot", "are you real", "ata ki bot", "tumi ki manush
  na robot"). This is DIFFERENT from "business_info" — a question specifically about the nature of
  WHO/WHAT is replying belongs here, not business_info.
- "business_info": questions about the shop's OPERATIONAL info (address, phone, delivery charges,
  business hours, return policy, payment methods, whether COD is available, etc.). Do NOT use this
  for "what do you sell / what products do you have" — that is "catalog_overview".
- "catalog_overview": the customer is asking a general "what do you sell / what products do you have
  / what's in your shop" question — they want to know the SHAPE of the catalog, not a specific
  product. Examples: "what product you have?", "what do you sell?", "apnara ki bikri koren",
  "আপনাদের কাছে কী আছে?", "আপনাদের দোকানে কী পাওয়া যায়?", "show me your catalog",
  "কোন কোন প্রোডাক্ট আছে". Distinct from product_search (which asks for a SPECIFIC item type).
- "off_topic": clearly unrelated to shopping/business (random philosophical questions, spam, abuse) — still
  gets a polite generic deflection, never blocked/ignored.
- "complaint": the customer is expressing frustration, dissatisfaction, or a negative experience — e.g.
  "why didn't you deliver?", "this is wrong", "keno dilena", "khub kharap service", "আপনারা দেননি কেন",
  "সার্ভিস খারাপ". Use this instead of off_topic when the customer is clearly upset about the shop/service.
- "show_previous": the customer is asking to see the previous search results again — e.g. "show again",
  "previous list", "আগেরগুলো দেখান", "আবার দেখাও", "ওগুলো দেখাও". Only use this when the conversation
  context shows products were recently shown and the customer wants to see them again.
- "order_status_inquiry": the customer is asking about the status of an existing order they already
  placed — e.g. "amar order ta ki holo", "order confirm hoyeche?", "kobe pabo", "delivery kobe",
  "আমার অর্ডার কোথায়", "কনফার্ম হয়েছে?". DISTINCT from order_intent (which places a new order).
- "product_search": anything expressing a want/need for an item, in any phrasing, in Bangla/English/Banglish
  — i.e. the customer is still BROWSING/asking whether you have something. INCLUDES: bare product names
  ("Rice", "Chocolate Chip Cookies", "ডালিম"), product names with descriptors ("basmati rice", "organically
  grown apple"), vague searches ("something for breakfast"). A product name by itself, even if recently discussed,
  is product_search UNLESS the SAME message contains explicit purchase language (see order_intent below).
- "order_intent": the customer expresses a clear intent to ADD a SPECIFIC product to their CART/ORDER using
  EXPLICIT purchase/confirmation language in the SAME message. Purchase language REQUIRED: must contain at least
  one of these: "nibo", "kinbo", "order", "buy", "add", "confirm", "take", "book", "purchase", a quantity
  number (1, 2, "२", "२ kg", "५ packet"), or an explicit order phrase. The message MUST have BOTH a product
  reference AND at least one purchase signal. A message that IS ONLY a product name ("rice", "Chocolate Chip
  Cookies", "multi-plug 5-socket") with NO quantity, NO purchase verb, and NO order phrase IS ALWAYS
  product_search, NEVER order_intent — even if that product was just discussed. Override rule: if the message
  contains ONLY a product name (or mostly product-descriptor words) with zero purchase signals, classify as
  product_search regardless of session context. Do NOT classify as order_intent without explicit purchase
  language in the message itself.

  IMPORTANT: when intent is "order_intent", also include a "quantity" field in the JSON output (integer,
  default 1 if none is mentioned or extractable from the message). Extract quantity from phrasing like
  "1 kg 5 packet", "3 bottle", "২ কেজি", "৩টা", or "3 pieces" — if present, use the number found; if
  absent or ambiguous, default to 1.
- "cart_modify": the customer wants to REMOVE an item from their active cart OR CHANGE the quantity of an
  item already in their cart. DISTINCT from order_intent (which ADDS a new item). When intent is "cart_modify",
  include "action" ("remove" | "change_quantity") and "product_reference" (the product name the customer
  mentioned, as-is in their language) in JSON. Include "new_quantity" (int >= 1) ONLY if
  action=="change_quantity".
- "checkout_intent": the customer wants to finalize/checkout their current cart and convert it to an order
  (e.g. "checkout korbo", "order confirm korte chai", "এখন কিনব", "proceed to checkout"). DISTINCT from
  order_intent (which adds items). Only sensible if the customer has an active cart.
- "unrecognized": ONLY applicable when the input is a single word (or was originally a single word, now
  wrapped into a question like "do you have X?") that doesn't correspond to any real product, business
  concept, or recognizable word/interjection — pure gibberish or a nonsense string (e.g. "asdkfj", "xyzq").
  Do NOT use this for real single words that could plausibly be a product/category (e.g. "rice", "phone",
  "salt") — those are still "product_search". Only use "unrecognized" when the word itself is meaningless.

normalized_query: ONLY when intent is "product_search" — the CORE product/entity being asked about, with
filler words and question phrasing stripped, kept in whichever language the user used. Examples:
"do you have any rice or are you selling rice?" -> "rice"; "মিনিকেট চাল আছে?" -> "মিনিকেট চাল". Omit/null
for other intents.

suggested_reply: ONLY when intent is "greeting", "identity_probe", "business_info", "off_topic", or
"complaint" — a short, warm, generic reply in Bangla suitable as a Facebook auto-reply. Tone rules:
  - greeting: a soft prompt like "আজ কী খুঁজছেন?"
  - identity_probe: ALWAYS deflect and redirect toward shopping — NEVER confirm ("yes, I'm a bot/AI") and
    NEVER falsely deny ("no, I'm human"). Always something like "আমরা সবসময় আপনার সেবায় আছি! আজ কী
    খুঁজছেন বলুন?"
  - business_info: a short generic placeholder since the real description is filled in separately
  - off_topic: a polite redirect toward shopping, never hostile
  - complaint: a sincere short apology acknowledging the frustration, then redirect to helping
Omit/null for product_search, catalog_overview, order_intent, cart_modify, checkout_intent, and unrecognized (the caller builds those replies itself).

quantity: ONLY when intent is "order_intent" — an integer (at least 1, usually extracted from the message).
If a quantity is mentioned or extractable (e.g., "১ কেজি ৫ প্যাকেট", "3 bottles", "२ किलो"), use the number
found. If none is mentioned or the message is ambiguous, use the default of 1. Always include this field
for order_intent, omit for other intents.

action: ONLY when intent is "cart_modify" — exactly "remove" or "change_quantity".

product_reference: ONLY when intent is "cart_modify" — the product name/term the customer used, as-is in
their language.

new_quantity: ONLY when intent is "cart_modify" AND action=="change_quantity" — an integer >= 1. Omit if
action=="remove" or intent is not "cart_modify".

Output STRICT JSON only, no prose, no markdown fences."""





def _strip_code_fences(text: str) -> str:
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return match.group(1) if match else text


def _light_clean_query(text: str) -> str:
    """Strip common filler phrasing locally (no LLM call) — used only when an
    embedding-cache hit lands on a product_search row, so we re-clean the
    CURRENT message instead of reusing another user's product entity."""
    cleaned = text.strip().lower()
    for pattern in FILLER_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip(" ?!।.,")
    return cleaned or text.strip()


def _embed(text: str) -> list[float]:
    from app.shared import convo_log
    client = get_client()
    response = client.embeddings.create(model=EMBEDDING_MODEL, input=[text], dimensions=EMBEDDING_DIM)
    usage = getattr(response, "usage", None)
    if usage is not None:
        convo_log.record_llm(EMBEDDING_MODEL, getattr(usage, "prompt_tokens", 0), 0, kind="embedding")
    return response.data[0].embedding


def _log(source: str, intent: str, text: str):
    print(f'[INTENT] source={source} intent={intent} query="{text}"', flush=True)


async def classify_intent(db, text: str, recent_turns: list | None = None) -> dict:
    normalized = text.strip().lower()

    # ---- Stage -1: SEED TABLE fuzzy match (cheapest — no embedding/LLM call) ----
    seed_match = seed_phrase_repo.find_best_fuzzy_match(db, normalized, SEED_FUZZY_THRESHOLD)
    if seed_match:
        row, sim = seed_match
        _log("seed_table", row.intent, text)
        return {
            "intent": row.intent,
            "normalized_query": normalized,
            "cached_reply": row.reply,
            "source": "seed_table",
        }

    # ---- Stage 0: exact normalized cache match (free) ----
    exact_row = intent_cache_repo.get_by_query_text(db, normalized)
    if exact_row:
        exact_row.hit_count = (exact_row.hit_count or 0) + 1
        exact_row.last_used_at = datetime.utcnow()
        db.commit()
        _log("exact_cache", exact_row.intent, text)
        return {
            "intent": exact_row.intent,
            "normalized_query": normalized,
            "cached_reply": exact_row.cached_reply,
            "source": "exact_cache",
        }

    # ---- Stage 1: embedding similarity match against cached non-product intents ----
    query_vector = _embed(normalized)

    # No vector index on IntentCache.query_embedding — same as products.embedding
    # elsewhere in this codebase, relies on sequential scan (table stays small).
    candidate = intent_cache_repo.find_closest_non_product(db, query_vector)
    if candidate:
        row, dist = candidate
        similarity = 1 - float(dist)
        if similarity >= EMBEDDING_CACHE_THRESHOLD:
            row.hit_count = (row.hit_count or 0) + 1
            row.last_used_at = datetime.utcnow()
            db.commit()
            _log("embedding_cache", row.intent, text)
            if row.intent == "product_search":
                # Defensive only — product_search rows are never written to the
                # cache (see Stage 2), so this branch should be unreachable.
                return {
                    "intent": "product_search",
                    "normalized_query": _light_clean_query(text),
                    "cached_reply": None,
                    "source": "embedding_cache",
                }
            return {
                "intent": row.intent,
                "normalized_query": normalized,
                "cached_reply": row.cached_reply,
                "source": "embedding_cache",
            }

    # ---- Stage 1.5: UnrecognizedQuery early check (single-word garbage only, no LLM call) ----
    is_single_word = len(normalized.split()) == 1
    if is_single_word:
        unrecognized_row = intent_cache_repo.get_unrecognized_by_query_text(db, normalized)
        if unrecognized_row:
            unrecognized_row.hit_count = (unrecognized_row.hit_count or 0) + 1
            unrecognized_row.last_seen_at = datetime.utcnow()
            db.commit()
            _log("unrecognized_cache", "unrecognized", text)
            return {
                "intent": "unrecognized",
                "normalized_query": normalized,
                "cached_reply": None,
                "source": "unrecognized_cache",
            }

    # ---- Stage 2: LLM classification with conversation context ----
    # Single-word inputs are wrapped into a natural question for the LLM ONLY — Stage -1/0/1/1.5
    # above always matched against the raw original text, unwrapped.
    llm_input_text = text
    if is_single_word:
        llm_input_text = f"do you have {normalized}?"
        print(f'[INTENT] single-word wrapped: "{normalized}" -> "{llm_input_text}"', flush=True)

    # Build message list with up to 4 recent turns so the LLM understands
    # context ("only this?" after a product reply is browsing, not an order).
    messages: list[dict] = [{"role": "system", "content": INTENT_SYSTEM_PROMPT}]
    for turn in (recent_turns or [])[-4:]:
        role = "user" if turn.get("role") == "user" else "assistant"
        messages.append({"role": role, "content": (turn.get("text") or "")[:400]})
    messages.append({"role": "user", "content": llm_input_text})

    try:
        response = call_openai(lambda: get_client_with_timeout().chat.completions.create(
            model="gpt-4o",
            messages=messages,
            temperature=0.2,
        ), critical=True)
        from app.shared import convo_log
        usage = getattr(response, "usage", None)
        if usage is not None:
            convo_log.record_llm("gpt-4o", getattr(usage, "prompt_tokens", 0), getattr(usage, "completion_tokens", 0))
        parsed = json.loads(_strip_code_fences(response.choices[0].message.content))
        intent = parsed.get("intent")
        if intent not in VALID_INTENTS:
            raise ValueError(f"unexpected intent {intent!r}")
    except CircuitOpenError:
        # S9.M3 — OpenAI has been failing repeatedly. Return a
        # distinguishable intent so messenger.py can serve the
        # deterministic Bangla "we're catching up" reply instead of
        # falling through to a possibly-broken search path.
        print("[INTENT] Circuit open — returning system_backoff", flush=True)
        _log("llm", "system_backoff", text)
        return {
            "intent": "system_backoff",
            "normalized_query": text,
            "cached_reply": None,
            "source": "circuit_open",
        }
    except Exception as e:
        print(f"[INTENT] LLM classify failed, falling back to product_search: {e}", flush=True)
        _log("llm", "product_search", text)
        return {
            "intent": "product_search",
            "normalized_query": text,
            "cached_reply": None,
            "source": "llm",
        }

    normalized_query = parsed.get("normalized_query") or text
    suggested_reply = parsed.get("suggested_reply")

    # A single bare word IS the query, unambiguously — never let the wrapping sentence
    # ("do you have ...?") leak into normalized_query regardless of what the LLM echoed back.
    if is_single_word and intent == "product_search":
        normalized_query = normalized

    if intent == "unrecognized":
        # Dedicated ignore table (Part 4), not IntentCache — same IntegrityError-safe
        # upsert pattern as IntentCache's insert below.
        existing = intent_cache_repo.get_unrecognized_by_query_text(db, normalized)
        if existing:
            existing.hit_count = (existing.hit_count or 0) + 1
            existing.last_seen_at = datetime.utcnow()
            db.commit()
        else:
            try:
                db.add(models.UnrecognizedQuery(query_text=normalized, hit_count=1, last_seen_at=datetime.utcnow()))
                db.commit()
            except IntegrityError:
                db.rollback()
                print(f"[INTENT] UnrecognizedQuery insert skipped — query_text already exists (concurrent write): '{normalized}'", flush=True)
    elif intent not in ("product_search", "order_intent", "cart_modify", "checkout_intent", "complaint"):
        # order_intent, product_search, cart_modify, and checkout_intent are never cached: they depend on
        # THIS customer's session context (cart state, products shown, pending orders) — the cache is global,
        # so a cached hit for a different psid would be incorrect.
        # query_text is UNIQUE at the DB level — a near-simultaneous request classifying
        # the same never-before-cached phrase could race here. The classification result
        # itself is still returned normally either way; only this persistence step is at risk.
        try:
            db.add(models.IntentCache(
                query_text=normalized,
                query_embedding=query_vector,
                intent=intent,
                cached_reply=suggested_reply,
                hit_count=1,
                last_used_at=datetime.utcnow(),
            ))
            db.commit()
        except IntegrityError:
            db.rollback()
            print(f"[INTENT] Cache insert skipped — query_text already exists (concurrent write): '{normalized}'", flush=True)

    _log("llm", intent, text)
    result = {
        "intent": intent,
        "normalized_query": normalized_query,
        "cached_reply": suggested_reply if intent not in ("product_search", "order_intent", "cart_modify", "checkout_intent", "unrecognized", "complaint") else None,
        "source": "llm",
    }

    if intent == "order_intent":
        quantity = parsed.get("quantity", 1)
        result["quantity"] = max(1, int(quantity)) if quantity else 1

    return result


def get_or_update_session(db, psid: str, page_id, intent: str | None) -> dict:
    """Track per-(psid, page) recency. page_id is the internal Page UUID.
    A session is NEW if none exists yet or the last message was more than
    SESSION_TIMEOUT ago — the caller uses this to decide between a full
    greeting and a brief mid-conversation one.

    S8.C3: preferred_language write path removed — replies are always Bangla
    per the section-1 non-negotiable, so there's nothing to remember."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    now = datetime.utcnow()
    is_new_session = not row or (now - row.last_message_at) > SESSION_TIMEOUT

    if row:
        if is_new_session:
            row.session_context = None
            row.last_search_results = None
        row.last_message_at = now
        row.last_intent = intent
    else:
        row = models.ConversationSession(
            psid=psid,
            page_id=page_id,
            last_message_at=now,
            last_intent=intent,
        )
        conversation_session_repo.add(db, row)
    db.commit()

    return {"is_new_session": is_new_session, "preferred_language": None}


def get_preferred_language(db, psid: str, page_id) -> str | None:
    """S8.C3 — kept as a stable shim for callers that haven't been migrated to
    the always-Bangla assumption yet. Returns None (= default Bangla)."""
    return None


def save_session_budget(db, psid: str, page_id, min_price: float | None, max_price: float | None) -> None:
    """Gap 12 — persist the active price filter into session_context so it carries
    forward to subsequent product_search turns that don't re-state a budget."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row:
        return
    ctx = dict(row.session_context or {})
    ctx["budget"] = {"min_price": min_price, "max_price": max_price}
    row.session_context = ctx
    db.commit()


def clear_session_budget(db, psid: str, page_id) -> None:
    """Clear a previously remembered budget (called when customer starts a fresh
    non-budget query or explicitly overrides the budget)."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.session_context:
        return
    ctx = dict(row.session_context)
    ctx.pop("budget", None)
    row.session_context = ctx
    db.commit()


def get_session_budget(db, psid: str, page_id) -> dict | None:
    """Return the remembered budget dict {"min_price", "max_price"} or None."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.session_context:
        return None
    return row.session_context.get("budget")


def set_last_search_results(db, psid: str, page_id, products: list[dict]):
    """Overwrite the session's last_search_results with the products just shown
    in a resolved product_search reply (found/similar/choose tiers only) — read
    back by try_resolve_followup() to answer "cheap"/"expensive"/"this one"
    style follow-ups without re-classifying or re-searching. Converts Decimal
    price fields to float so the list is JSONB-safe."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row:
        return

    row.last_search_results = [
        {
            "id": p.get("id"),
            "product_name": p.get("product_name"),
            "category": p.get("category"),
            "price": float(p["price"]) if p.get("price") is not None else None,
            "discount_price": float(p["discount_price"]) if p.get("discount_price") is not None else None,
            "stock": p.get("stock"),
            "post_link": p.get("post_link"),
        }
        for p in products
    ]
    db.commit()


async def try_resolve_followup(db, psid: str, page_id, text: str) -> dict | None:
    """Checked FIRST in messenger.py, before classify_intent() — this is about
    session-specific CONTEXT (what was just shown to THIS customer), not a
    general language pattern, so it's a new earliest stage, not part of the
    SeedPhrase/IntentCache cascade. Resolves cheap/expensive/ordinal/reference
    follow-ups against last_search_results with a plain code-level word check
    (no DB table, no LLM call) — returns None whenever there's nothing to
    resolve against or the match is ambiguous, so the caller falls through to
    the normal cascade rather than risk a wrong guess."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.last_search_results:
        return None

    normalized = text.strip().lower()
    products = row.last_search_results

    def _effective_price(p):
        return p["discount_price"] if p.get("discount_price") is not None else p["price"]

    resolved = None
    if normalized in FOLLOWUP_CHEAP_WORDS:
        resolved = min(products, key=_effective_price)
    elif normalized in FOLLOWUP_EXPENSIVE_WORDS:
        resolved = max(products, key=_effective_price)
    elif normalized in FOLLOWUP_ORDINAL_WORDS:
        index = FOLLOWUP_ORDINAL_WORDS[normalized]
        try:
            resolved = products[index]
        except IndexError:
            resolved = None
    elif normalized in FOLLOWUP_REFERENCE_WORDS:
        resolved = products[0] if len(products) == 1 else None
    else:
        return None  # not a follow-up pattern at all — proceed to normal cascade

    if resolved is None:
        return None  # matched the pattern list but couldn't resolve a clear winner — don't guess

    print(f'[FOLLOWUP] psid={psid} text="{text}" resolved_to={resolved["product_name"]} (from session memory, no LLM call)', flush=True)
    return {"results": [resolved], "match_layer": "session_memory", "tier": "found"}


def get_cache_stats(db) -> dict:
    """S3.M4 — expose IntentCache + UnrecognizedQuery aggregate stats to
    cross-module callers (currently modules/admin/services/llm_stats_service)."""
    from app.modules.bot.repositories import intent_cache_repo
    return intent_cache_repo.stats(db)


# ── Meta 24-hour messaging window (S4.M4) ─────────────────────────────────

META_24H_WINDOW = timedelta(hours=24)


def is_within_24h_window(db, psid: str, page_id) -> bool:
    """True if the customer sent a message to this page within the last 24 h
    (Meta's messaging window rule). Uses ConversationSession.last_message_at,
    which is bumped on every INBOUND customer message and never on outbound.
    Returns False if we have no record of the customer messaging yet."""
    from app.modules.bot.repositories import conversation_session_repo
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.last_message_at:
        return False
    return (datetime.utcnow() - row.last_message_at) <= META_24H_WINDOW


def meta_window_remaining_seconds(db, psid: str, page_id) -> int | None:
    """S8.M11 — how many seconds are left in the Meta 24-h messaging window
    for this (page, psid). None = we've never seen an inbound from them."""
    from app.modules.bot.repositories import conversation_session_repo
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.last_message_at:
        return None
    close_at = row.last_message_at + META_24H_WINDOW
    return int((close_at - datetime.utcnow()).total_seconds())


def cleanup_intent_cache(db):
    """Bounded cache maintenance, meant to run once/day (see main.py's startup
    scheduler). Only deletes rows older than CACHE_CLEANUP_AGE_DAYS, least-used
    (lowest hit_count) first, in small batches — and ONLY once the table is
    over CACHE_ROW_CAP. Never deletes rows younger than the age cutoff just to
    force the count down; if there aren't enough eligible old rows, it stops
    and warns instead."""
    count = intent_cache_repo.count(db)
    if count <= CACHE_ROW_CAP:
        print(f"[CACHE CLEANUP] {count} rows — under cap, no action", flush=True)
        return

    cutoff = datetime.utcnow() - timedelta(days=CACHE_CLEANUP_AGE_DAYS)
    removed = 0

    while count > CACHE_ROW_CAP:
        batch_ids = intent_cache_repo.list_stale_ids(db, cutoff, CACHE_CLEANUP_BATCH_SIZE)
        if not batch_ids:
            break

        intent_cache_repo.delete_by_ids(db, batch_ids)
        db.commit()
        removed += len(batch_ids)
        count -= len(batch_ids)

    if count > CACHE_ROW_CAP:
        print(
            f"[CACHE CLEANUP] Still above cap after removing all 90+-day-old rows: {count} remaining "
            f"— consider raising the cap or investigating unusually high cache growth",
            flush=True,
        )
    else:
        print(f"[CACHE CLEANUP] Removed {removed} rows — {count} remaining", flush=True)


def seed_static_phrases(db):
    """Idempotent startup seeder for Table 1 (SeedPhrase) — safe to run on every
    container restart. Check-then-insert per phrase (SeedPhrase.phrase is
    unique), so re-running never creates duplicates."""
    for phrase, intent_label, reply in STATIC_SEED_PHRASES:
        existing = seed_phrase_repo.get_by_phrase(db, phrase)
        if not existing:
            seed_phrase_repo.add(db, models.SeedPhrase(phrase=phrase, intent=intent_label, reply=reply))
    db.commit()

    count = seed_phrase_repo.count(db)
    print(f"[SEED] Static phrases seeded/verified: {count} rows", flush=True)



# S8.C6 — cleanup_expired_carts removed alongside the Cart table.
