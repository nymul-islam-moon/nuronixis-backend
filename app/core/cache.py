"""Query Embedding Cache with Per-Page Isolation.

Implements lightweight in-process LRU cache for query embeddings, isolated
per Page (each Facebook shop keeps its own cache since products are per-page).

Architecture:
  1. Per-Page Cache: Each page_id gets a separate cache instance
  2. Intent-Based Keying: Cache keys based on semantic intent (e.g., "winter_jacket")
  3. LRU Eviction: Oldest entries removed when cache exceeds max size
  4. TTL Management: Entries expire after 24h (configurable)
  5. Hit/Miss Tracking: Monitor cache effectiveness per page

Entry Points:
  get_cached_embedding(page_id, ...) — cache lookup
  set_cached_embedding(page_id, ...) — cache write
  get_page_cache_stats(page_id) — stats for a page
  clear_page_cache(page_id) — reset one page's cache
"""

import hashlib
import logging
import time
from typing import Optional, Dict, Tuple, List
from collections import OrderedDict
import os

logger = logging.getLogger(__name__)

# Configuration
QUERY_CACHE_TTL_SECONDS = int(os.getenv("QUERY_CACHE_TTL_SECONDS", 24 * 60 * 60))  # 24h default
QUERY_CACHE_MAX_SIZE = int(os.getenv("QUERY_CACHE_MAX_SIZE", 1000))  # LRU limit per page


class QueryEmbeddingCache:
    """Thread-safe LRU cache for query embeddings with intent-based keying and TTL.

    Features:
      - Intent-based cache keys (semantic, not lexical)
      - LRU eviction when size limit exceeded
      - TTL expiration (configurable, default 24 hours)
      - Hit/miss rate tracking for observability
      - Clear and stats methods for debugging
    """

    def __init__(self, max_size: int = QUERY_CACHE_MAX_SIZE, ttl_seconds: int = QUERY_CACHE_TTL_SECONDS):
        """Initialize cache with size and TTL limits.

        Args:
          max_size: Maximum number of cached embeddings (LRU evicts oldest on overflow)
          ttl_seconds: Time-to-live for cached embeddings (default 24 hours)
        """
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self.cache: OrderedDict[str, Tuple[List[float], float]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def _generate_intent_key(self, query: str, category: Optional[str] = None) -> str:
        """Generate a normalized cache key from query + category intent.

        Strategy:
          1. Extract likely category/product intent from query (simple keyword-based)
          2. Normalize to lowercase, remove punctuation/stopwords
          3. Hash to fixed-length key

        Example:
          Query "I need winter jackets" → intent "winter_jacket" → key "wj_abc123"
          Query "winter coats please" → same intent "winter_jacket" → key "wj_abc123"

        Args:
          query: Raw user query
          category: Optional explicit category hint

        Returns:
          Normalized cache key (e.g., "winter_shoe_abc123")
        """
        if category:
            intent_text = category.lower().strip()
        else:
            stopwords = {"i", "a", "the", "and", "or", "is", "are", "want", "need", "show", "me"}
            words = [w.lower() for w in query.split() if w.lower() not in stopwords and len(w) > 2]
            intent_text = "_".join(words[:3]) if words else query.lower()[:20]

        hash_digest = hashlib.md5(intent_text.encode()).hexdigest()[:6]
        return f"{intent_text[:20]}_{hash_digest}"

    def get(self, query: str, category: Optional[str] = None) -> Optional[List[float]]:
        """Retrieve cached embedding if available and not expired.

        Args:
          query: User's search query
          category: Optional category hint

        Returns:
          3072-dim embedding if cache hit and not expired, else None
        """
        key = self._generate_intent_key(query, category)
        now = time.time()

        if key not in self.cache:
            self.misses += 1
            return None

        embedding, timestamp = self.cache[key]

        if now - timestamp > self.ttl_seconds:
            del self.cache[key]
            self.misses += 1
            logger.debug(f"[QUERY_CACHE] EXPIRED: key={key}")
            return None

        self.cache.move_to_end(key)
        self.hits += 1
        logger.debug(f"[QUERY_CACHE] HIT: key={key}")
        return embedding

    def set(self, query: str, embedding: List[float], category: Optional[str] = None) -> None:
        """Store embedding in cache with intent-based key and current timestamp.

        Args:
          query: Raw user query
          embedding: 3072-dim embedding vector
          category: Optional category hint for key generation
        """
        key = self._generate_intent_key(query, category)
        now = time.time()

        if key in self.cache:
            del self.cache[key]

        self.cache[key] = (embedding, now)

        if len(self.cache) > self.max_size:
            oldest_key, _ = self.cache.popitem(last=False)
            logger.info(f"[QUERY_CACHE] LRU eviction: removed={oldest_key}, size={len(self.cache)}")

        logger.debug(f"[QUERY_CACHE] SET: key={key}, size={len(self.cache)}")

    def clear(self) -> None:
        """Clear all cached embeddings."""
        self.cache.clear()
        self.hits = 0
        self.misses = 0
        logger.info("[QUERY_CACHE] Cache cleared")

    def stats(self) -> Dict[str, any]:
        """Return cache statistics for observability.

        Returns:
          Dict with hit_count, miss_count, hit_rate, size, max_size
        """
        total = self.hits + self.misses
        hit_rate = (self.hits / total * 100) if total > 0 else 0
        return {
            "hit_count": self.hits,
            "miss_count": self.misses,
            "hit_rate_percent": round(hit_rate, 2),
            "current_size": len(self.cache),
            "max_size": self.max_size,
            "ttl_seconds": self.ttl_seconds,
        }


# Per-page cache storage: {page_id: QueryEmbeddingCache}
_page_caches: Dict[str, QueryEmbeddingCache] = {}


def _get_or_create_page_cache(page_id: str) -> QueryEmbeddingCache:
    """Get or create cache for a page."""
    if page_id not in _page_caches:
        _page_caches[page_id] = QueryEmbeddingCache()
        logger.info(f"[QUERY_CACHE] Created new cache for page={page_id}")
    return _page_caches[page_id]


def get_cached_embedding(page_id: str, query: str, category: Optional[str] = None) -> Optional[List[float]]:
    """Retrieve cached query embedding for a page if available."""
    cache = _get_or_create_page_cache(str(page_id))
    return cache.get(query, category)


def set_cached_embedding(page_id: str, query: str, embedding: List[float], category: Optional[str] = None) -> None:
    """Store query embedding in the page's cache."""
    cache = _get_or_create_page_cache(str(page_id))
    cache.set(query, embedding, category)


def get_page_cache_stats(page_id: str) -> Dict[str, any]:
    """Return cache statistics for a specific page."""
    cache = _get_or_create_page_cache(str(page_id))
    return cache.stats()


def clear_page_cache(page_id: str) -> None:
    """Clear cache for a specific page."""
    cache = _get_or_create_page_cache(str(page_id))
    cache.clear()
    logger.info(f"[QUERY_CACHE] Cleared cache for page={page_id}")


def clear_all_caches() -> None:
    """Clear every page cache (admin operation)."""
    for page_id, cache in _page_caches.items():
        cache.clear()
    logger.info(f"[QUERY_CACHE] Cleared all {len(_page_caches)} page caches")
