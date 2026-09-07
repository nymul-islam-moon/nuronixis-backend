"""Predefined business type catalogue used for page setup and messenger answers.

Page owners select one or more types during first-login setup. The selected
keys are stored in BusinessProfile.business_types (JSONB array). The messenger
reads them to answer customer questions like "what do you sell?" without any
LLM call for building a catalog summary.
"""

BUSINESS_TYPES: list[dict] = [
    {"key": "clothing_fashion",    "label_en": "Clothing & Fashion",      "label_bn": "পোশাক ও ফ্যাশন",           "emoji": "👗"},
    {"key": "food_beverage",       "label_en": "Food & Beverage",         "label_bn": "খাবার ও পানীয়",            "emoji": "🍽️"},
    {"key": "grocery",             "label_en": "Grocery",                 "label_bn": "গ্রোসারি",                  "emoji": "🛒"},
    {"key": "electronics",         "label_en": "Electronics",             "label_bn": "ইলেকট্রনিক্স",             "emoji": "📱"},
    {"key": "beauty_cosmetics",    "label_en": "Beauty & Cosmetics",      "label_bn": "বিউটি ও কসমেটিক্স",        "emoji": "💄"},
    {"key": "home_living",         "label_en": "Home & Living",           "label_bn": "হোম ও লিভিং",              "emoji": "🏠"},
    {"key": "health_medicine",     "label_en": "Health & Medicine",       "label_bn": "স্বাস্থ্য ও ওষুধ",         "emoji": "💊"},
    {"key": "jewelry_accessories", "label_en": "Jewelry & Accessories",   "label_bn": "জুয়েলারি ও এক্সেসরিজ",   "emoji": "💍"},
    {"key": "sports_fitness",      "label_en": "Sports & Fitness",        "label_bn": "স্পোর্টস ও ফিটনেস",        "emoji": "⚽"},
    {"key": "books_stationery",    "label_en": "Books & Stationery",      "label_bn": "বই ও স্টেশনারি",           "emoji": "📚"},
    {"key": "toys_baby",           "label_en": "Toys & Baby Products",    "label_bn": "খেলনা ও শিশু পণ্য",        "emoji": "🧸"},
    {"key": "automotive",          "label_en": "Automotive",              "label_bn": "অটোমোটিভ",                  "emoji": "🚗"},
    {"key": "services",            "label_en": "Services",                "label_bn": "সেবা",                      "emoji": "🛠️"},
    {"key": "adult_products",      "label_en": "Adult Products",          "label_bn": "প্রাপ্তবয়স্কদের পণ্য",    "emoji": "🔞"},
    {"key": "general_mixed",       "label_en": "General / Mixed",         "label_bn": "সাধারণ / মিশ্র",           "emoji": "🛍️"},
]

# Quick lookup by key
_BY_KEY: dict[str, dict] = {t["key"]: t for t in BUSINESS_TYPES}


def get_labels(keys: list[str], lang: str = "en") -> list[str]:
    """Return display labels for a list of type keys in the given language."""
    field = "label_bn" if lang == "bn" else "label_en"
    return [_BY_KEY[k][field] for k in keys if k in _BY_KEY]


def build_description(keys: list[str], lang: str = "en") -> str:
    """Build a short human-readable description from selected business type keys.

    Used by _get_catalog_summary() and as LLM context — no LLM call needed.
    """
    if not keys:
        return "আমরা বিভিন্ন পণ্য ও সেবা প্রদান করি।" if lang == "bn" else "We offer a variety of products and services."

    # Category labels are always shown in English — brand names / product-type
    # terms read cleaner untranslated, and the surrounding sentence handles the
    # localised wrapper.
    labels = get_labels(keys, "en")
    joined = ", ".join(labels)
    if lang == "bn":
        return f"আমরা বিক্রি করি: {joined}। 🛍️"
    return f"We sell: {joined}. 🛍️"
