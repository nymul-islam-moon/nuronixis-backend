"""Business Information Handler - Extract & Respond to Structured Queries.

Identifies when a customer is asking for structured business info (delivery charge,
payment methods, hours, etc.) and returns data from settings instead of calling LLM.

This reduces API costs by 80% for these types of queries.

Entry Points:
  extract_business_info_type() — Keyword-based extraction (fast, deterministic)
  extract_business_info_type_semantic() — Embedding-based extraction (accurate, catches variations)
  get_business_info_response() — Look up and format the response
"""

import logging
import os
from typing import Optional
from app import models
from openai import OpenAI

logger = logging.getLogger(__name__)

# Semantic matching thresholds
SEMANTIC_SIMILARITY_THRESHOLD = 0.65  # Cosine similarity threshold for semantic match (lowered from 0.75 for better recall)
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIM = 1536

# Reference phrases for each business info type (used to generate embeddings)
BUSINESS_INFO_REFERENCE_PHRASES = {
    "delivery_charge": [
        "What is the delivery charge?",
        "How much does delivery cost?",
        "What is the shipping cost?",
        "How much is delivery?",
        "ডেলিভারি চার্জ কত?",
        "ডেলিভারি খরচ কত?",
        "ডেলিভারি টাকা কত?",
        "কত টাকা ডেলিভারি?",
        "delivery koto",
        "delivery charge",
        "deli koto",
    ],
    "delivery_zones": [
        "Where do you deliver?",
        "What is your service area?",
        "Do you deliver to my area?",
        "Which areas do you deliver to?",
        "কোথায় ডেলিভারি করেন?",
        "কোন এলাকায় ডেলিভারি?",
        "সেবা এলাকা কোথা?",
    ],
    "payment_methods": [
        "What payment methods do you accept?",
        "How can I pay?",
        "What payment options are available?",
        "Do you accept Bkash?",
        "কী পেমেন্ট পদ্ধতি আছে?",
        "কোন পেমেন্ট করা যায়?",
        "কিভাবে পে করব?",
        "বিকাশ-নগদ আছে?",
        "payment policy",
        "payment kobe",
        "ki payment",
        "kon payment",
    ],
    "business_hours": [
        "What are your business hours?",
        "When are you open?",
        "What time do you close?",
        "When do you open?",
        "খোলা থাকে কখন?",
        "দোকান খোলা আছে?",
        "কখন খোলা থাকেন?",
        "সময় কত?",
        "open time",
        "kobe khola",
        "kobe bondho",
        "khola ache",
    ],
    "return_policy": [
        "What is your return policy?",
        "Can I return this?",
        "Do you have a money-back guarantee?",
        "What is your warranty?",
        "রিটার্ন পলিসি কী?",
        "ফেরত দিতে পারব?",
        "গ্যারান্টি আছে?",
        "টাকা ফেরত পাব?",
        "return kora jai",
        "ferat dibo",
        "guarantee ache",
    ],
}

# Map structured info types to keywords
BUSINESS_INFO_KEYWORDS = {
    "delivery_charge": [
        "delivery charge", "delivery cost", "shipping cost",
        "how much delivery", "how much to deliver",
        "delivery koto", "delivery charge koto", "কত delivery",
        "ডেলিভারি চার্জ", "ডেলিভারি খরচ",
        # Common typos and variations
        "delevery charge", "delevery cost", "delevery",
        "pay delivery", "pay delevery",
        "charge first", "how much charge"
    ],
    "delivery_zones": [
        "delivery area", "service area", "where do you deliver",
        "do you deliver to", "deliver to", "service",
        "deliver kothay", "কোথায় ডেলিভারি", "এলাকা",
        # Typo variations
        "delevery area", "service area", "dhaka", "outside dhaka"
    ],
    "payment_methods": [
        "payment method", "how to pay", "payment",
        "do you accept", "accept payment",
        "payment kobe", "কী পেমেন্ট", "পেমেন্ট",
        # Typo variations
        "payment method", "what payment", "which payment", "payement"
    ],
    "business_hours": [
        "open when", "working hours", "business hours",
        "are you open", "opening time", "closing time",
        "খোলা", "বন্ধ", "সময়"
    ],
    "return_policy": [
        "return", "refund", "money back",
        "guarantee", "warranty", "retur",
        "রিটার্ন", "রিফান্ড"
    ]
}


def extract_business_info_type(query: str, intent: str) -> Optional[str]:
    """Determine which business info type is being asked about (keyword-based - fast path).

    Args:
      query: Customer's search query (lowercased)
      intent: Detected intent from LLM (e.g., "business_info")

    Returns:
      Info type ("delivery_charge", "payment_methods", etc.) or None if not structured
    """
    if intent != "business_info":
        return None

    query_lower = query.lower()

    for info_type, keywords in BUSINESS_INFO_KEYWORDS.items():
        for keyword in keywords:
            if keyword.lower() in query_lower:
                logger.debug(f"[BUSINESS_INFO] Matched {info_type} for query: {query[:50]}")
                return info_type

    # Not a structured query
    logger.debug(f"[BUSINESS_INFO] No structured match for query: {query[:50]} - will try semantic matching")
    return None


def extract_business_info_type_semantic(query: str, intent: str) -> Optional[str]:
    """Determine which business info type is being asked about (semantic/embedding-based - accurate path).

    This function uses embeddings to understand the semantic meaning of the query,
    so it catches variations, typos, and queries in any language.

    Args:
      query: Customer's search query
      intent: Detected intent from LLM (e.g., "business_info")

    Returns:
      Info type ("delivery_charge", "payment_methods", etc.) or None if uncertain
    """
    if intent != "business_info":
        return None

    try:
        # Initialize OpenAI client for embeddings
        api_key = os.getenv("OPEN_AI_API_KEY")
        if not api_key:
            logger.warning("[BUSINESS_INFO] OPEN_AI_API_KEY not set, semantic matching disabled")
            return None

        client = OpenAI(api_key=api_key)

        # Get embedding for the customer's query
        query_response = client.embeddings.create(
            model=EMBEDDING_MODEL,
            input=query,
            dimensions=EMBEDDING_DIM
        )
        query_embedding = query_response.data[0].embedding

        best_match = None
        best_similarity = 0

        # Compare query embedding to each info type's reference phrases
        for info_type, reference_phrases in BUSINESS_INFO_REFERENCE_PHRASES.items():
            # Get embeddings for all reference phrases
            ref_response = client.embeddings.create(
                model=EMBEDDING_MODEL,
                input=reference_phrases,
                dimensions=EMBEDDING_DIM
            )

            # Calculate cosine similarity to each reference phrase
            for ref_embedding in ref_response.data:
                similarity = _cosine_similarity(query_embedding, ref_embedding.embedding)

                if similarity > best_similarity:
                    best_similarity = similarity
                    best_match = info_type

        # Return match if above threshold
        if best_similarity >= SEMANTIC_SIMILARITY_THRESHOLD:
            logger.debug(f"[BUSINESS_INFO] Semantic match: {best_match} (similarity: {best_similarity:.3f}) for query: {query[:50]}")
            return best_match
        else:
            logger.debug(f"[BUSINESS_INFO] No semantic match above threshold for query: {query[:50]} (best: {best_similarity:.3f})")
            return None

    except Exception as e:
        logger.warning(f"[BUSINESS_INFO] Semantic matching failed: {e}")
        return None


def _cosine_similarity(vec_a, vec_b) -> float:
    """Calculate cosine similarity between two vectors."""
    import math

    dot_product = sum(a * b for a, b in zip(vec_a, vec_b))
    magnitude_a = math.sqrt(sum(a ** 2 for a in vec_a))
    magnitude_b = math.sqrt(sum(b ** 2 for b in vec_b))

    if magnitude_a == 0 or magnitude_b == 0:
        return 0.0

    return dot_product / (magnitude_a * magnitude_b)


def get_business_info_response(
    customer: models.Customer,
    info_type: str,
    zone_name: Optional[str] = None
) -> Optional[str]:
    """Retrieve structured business info and format response.

    Args:
      customer: Customer object with settings
      info_type: Type of info being requested
      zone_name: Optional specific zone (for delivery queries)

    Returns:
      Formatted response string or None if data not configured
    """

    if info_type == "delivery_charge":
        return _format_delivery_charge(customer, zone_name)

    elif info_type == "delivery_zones":
        return _format_delivery_zones(customer)

    elif info_type == "payment_methods":
        return _format_payment_methods(customer)

    elif info_type == "business_hours":
        return _format_business_hours(customer)

    elif info_type == "return_policy":
        return _format_return_policy(customer)

    return None


def _format_delivery_charge(customer: models.Customer, zone: Optional[str] = None) -> Optional[str]:
    """Format delivery charge response with sections."""
    if not customer.delivery_charge_inside:
        return None

    inside = customer.delivery_charge_inside
    outside = customer.delivery_charge_outside or inside

    # Check for specific zone query
    if zone and zone.lower() in ["dhaka", "ঢাকা"]:
        return (
            f"🚚 Delivery (Dhaka Area)\n"
            f"  ৳ {inside} Taka\n\n"
            f"🚚 ডেলিভারি (ঢাকা এলাকা)\n"
            f"  ৳ {inside} টাকা"
        )
    elif zone and zone.lower() in ["outside", "বাইরে"]:
        return (
            f"🚚 Delivery (Outside Dhaka)\n"
            f"  ৳ {outside} Taka\n\n"
            f"🚚 ডেলিভারি (ঢাকার বাইরে)\n"
            f"  ৳ {outside} টাকা"
        )

    # Generic response with sections
    return (
        f"📦 Delivery Charges\n"
        f"  • Inside Dhaka: ৳ {inside} Taka\n"
        f"  • Outside Dhaka: ৳ {outside} Taka\n\n"
        f"📦 ডেলিভারি চার্জ\n"
        f"  • ঢাকার ভিতরে: ৳ {inside} টাকা\n"
        f"  • ঢাকার বাইরে: ৳ {outside} টাকা"
    )


def _format_delivery_zones(customer: models.Customer) -> Optional[str]:
    """Format delivery zones response with sections."""
    if not customer.delivery_charge_inside:
        return None

    zones = ["Dhaka (inside)"]
    if customer.delivery_charge_outside:
        zones.append("Outside Dhaka")

    zones_str = ", ".join(zones)
    max_days = customer.max_delivery_days or "2-3"

    return (
        f"🗺️ Service Areas\n"
        f"  • {zones_str}\n"
        f"  • Delivery time: {max_days} days\n\n"
        f"🗺️ সেবা এলাকা\n"
        f"  • {zones_str}\n"
        f"  • ডেলিভারি সময়: {max_days} দিন"
    )


def _format_payment_methods(customer: models.Customer) -> Optional[str]:
    """Format payment methods response with sections."""
    methods_dict = customer.accepted_payment_methods or {}
    has_cod = customer.cod
    has_delivery_charge = customer.delivery_charge_required

    if not methods_dict and not has_cod:
        return None

    # Build payment methods list
    methods_list = []
    bangla_methods_list = []

    bangla_map = {
        "bkash": "বিকাশ",
        "nagad": "নগদ",
        "rocket": "রকেট",
        "bank transfer": "ব্যাংক ট্রান্সফার",
    }

    # Add online payment methods
    for method, number in methods_dict.items():
        method_display = method.replace("_", " ").title()
        methods_list.append(f"{method_display}" + (f" ({number})" if number else ""))
        bangla_display = bangla_map.get(method.lower(), method_display)
        bangla_methods_list.append(f"{bangla_display}" + (f" ({number})" if number else ""))

    # Add COD if enabled
    cod_status = ""
    if has_cod:
        if has_delivery_charge:
            cod_status = "Cash on Delivery (pay delivery charge first)"
            cod_status_bn = "ক্যাশ অন ডেলিভারি (ডেলিভারি চার্জ আগে পরিশোধ করুন)"
        else:
            cod_status = "Cash on Delivery"
            cod_status_bn = "ক্যাশ অন ডেলিভারি"
        methods_list.append(cod_status)
        bangla_methods_list.append(cod_status_bn)

    if not methods_list:
        return None

    methods_str = "\n  • ".join(methods_list)
    bangla_str = "\n  • ".join(bangla_methods_list)

    return (
        f"💳 Payment Methods\n"
        f"  • {methods_str}\n\n"
        f"💳 পেমেন্ট পদ্ধতি\n"
        f"  • {bangla_str}"
    )


def _format_business_hours(customer: models.Customer) -> Optional[str]:
    """Format business hours response with sections."""
    if not customer.business_hours:
        return None

    return (
        f"🕐 Business Hours\n"
        f"  {customer.business_hours}\n\n"
        f"🕐 ব্যবসার সময়\n"
        f"  {customer.business_hours}"
    )


def _format_return_policy(customer: models.Customer) -> Optional[str]:
    """Format return policy response with sections."""
    if not customer.return_policy:
        return None

    return (
        f"🔄 Return Policy\n"
        f"  {customer.return_policy}\n\n"
        f"🔄 রিটার্ন নীতি\n"
        f"  {customer.return_policy}"
    )
