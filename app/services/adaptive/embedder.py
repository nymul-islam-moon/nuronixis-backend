"""Multi-vector embedding for the adaptive pipeline.

For each product we produce THREE vectors:

    vec_identity — from identity_text (name + brand + category)
    vec_semantic — from semantic_text (LLM-enriched meta doc)
    vec_full     — from full_text (raw row; mean-pooled across chunks if long)

The three vectors serve different query types. See services/adaptive/search.py
for how they are combined at query time.

Batching:
- embed_product() sends all three texts in ONE OpenAI call (1 round-trip).
- embed_products_bulk() flattens N products' triples into a single call
  (or a few, respecting the token budget) so a 100-row CSV upload becomes
  1-2 API calls, not 300.

Truncation safety:
- vec_full text is chunked to <= EMBED_TOKEN_LIMIT tokens per chunk and
  the resulting chunk vectors are mean-pooled into ONE vec_full. This means
  vec_full ALWAYS produces a valid vector even for very long rows.
- identity_text and semantic_text are short by construction and never
  chunked (they are capped by the normalizer's tier max_tokens output).

Per-vector failure isolation:
- If a single row's embedding call fails, the row's status becomes "partial"
  with the failure noted; other rows in the same bulk call keep their vectors.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Iterable

from openai import OpenAI

from app.models import EMBEDDING_DIM
from app.shared.token_estimator import count_tokens

EMBEDDING_MODEL = "text-embedding-3-small"   # 1536 dims, ~$0.02/1M tokens
EMBED_TOKEN_LIMIT = 8000                      # safe cap under the model's 8192

# One bulk request handles up to ~2048 inputs OR ~300K tokens. We keep well
# under both limits so retries and headroom are cheap.
BULK_MAX_INPUTS = 512
BULK_MAX_TOKENS = 250_000


@dataclass
class ProductVectors:
    vec_identity: list[float] | None = None
    vec_semantic: list[float] | None = None
    vec_full: list[float] | None = None
    notes: list[dict] = field(default_factory=list)
    tokens_used: int = 0

    @property
    def complete(self) -> bool:
        return all(v is not None for v in (self.vec_identity, self.vec_semantic, self.vec_full))


def _client() -> OpenAI:
    return OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))


def _chunk_for_full(text: str) -> list[str]:
    """Split full_text so no chunk exceeds EMBED_TOKEN_LIMIT tokens.
    Chunk boundaries prefer newlines, then sentence stops, then words."""
    if not text:
        return []
    if count_tokens(text) <= EMBED_TOKEN_LIMIT:
        return [text]

    paragraphs = [p for p in text.split("\n") if p.strip()]
    if len(paragraphs) <= 1:
        # Fall back to sentence-ish splitting.
        paragraphs = [s for s in text.replace(". ", ".\n").split("\n") if s.strip()]

    chunks: list[str] = []
    buf: list[str] = []
    buf_tokens = 0
    for para in paragraphs:
        para_tokens = count_tokens(para)
        if buf and buf_tokens + para_tokens > EMBED_TOKEN_LIMIT:
            chunks.append("\n".join(buf))
            buf, buf_tokens = [], 0
        buf.append(para)
        buf_tokens += para_tokens
    if buf:
        chunks.append("\n".join(buf))

    # Any single chunk still too big → hard-slice on word boundaries.
    final: list[str] = []
    for chunk in chunks:
        if count_tokens(chunk) <= EMBED_TOKEN_LIMIT:
            final.append(chunk)
            continue
        words = chunk.split()
        window: list[str] = []
        for w in words:
            window.append(w)
            if count_tokens(" ".join(window)) >= EMBED_TOKEN_LIMIT:
                final.append(" ".join(window))
                window = []
        if window:
            final.append(" ".join(window))
    return final


def _mean_pool(vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return [0.0] * EMBEDDING_DIM
    dim = len(vectors[0])
    acc = [0.0] * dim
    for v in vectors:
        for i, x in enumerate(v):
            acc[i] += x
    n = float(len(vectors))
    pooled = [x / n for x in acc]
    # L2-normalize the pooled vector so cosine distance still makes sense.
    norm = math.sqrt(sum(x * x for x in pooled)) or 1.0
    return [x / norm for x in pooled]


def _embed_batch(texts: list[str]) -> tuple[list[list[float]], int]:
    """Send one embeddings.create call. Returns (vectors, total_tokens).
    Raises on API errors — callers wrap this."""
    if not texts:
        return [], 0
    response = _client().embeddings.create(model=EMBEDDING_MODEL, input=texts)
    vectors = [d.embedding for d in response.data]
    usage = getattr(response, "usage", None)
    tokens = int(getattr(usage, "total_tokens", 0)) if usage is not None else 0
    return vectors, tokens


def embed_product(identity_text: str, semantic_text: str, full_text: str) -> ProductVectors:
    """Embed one product's three texts in the fewest OpenAI calls possible.

    Identity and semantic go in a single 2-input call. Full is chunked if
    needed, and each chunk is sent in the SAME call (identity+semantic+chunks)
    so a single product = one HTTP round-trip regardless of chunk count."""
    result = ProductVectors()

    full_chunks = _chunk_for_full(full_text)
    inputs: list[str] = [identity_text or "", semantic_text or ""]
    inputs.extend(full_chunks)

    try:
        vectors, tokens = _embed_batch(inputs)
        result.tokens_used = tokens
    except Exception as exc:
        result.notes.append({"event": "embed_call_failed", "error": str(exc)})
        return result

    result.vec_identity = vectors[0] if vectors[0] else None
    result.vec_semantic = vectors[1] if vectors[1] else None
    chunk_vectors = vectors[2:]
    if chunk_vectors:
        try:
            result.vec_full = _mean_pool(chunk_vectors)
        except Exception as exc:
            result.notes.append({"event": "full_pool_failed", "error": str(exc)})
    return result


def _plan_bulk_inputs(items: list[tuple[int, list[str]]]) -> Iterable[list[tuple[int, str, int]]]:
    """Yield successive batches of (product_index, text, local_slot) tuples
    that fit under BULK_MAX_INPUTS and BULK_MAX_TOKENS. Each product's texts
    are kept together in the SAME batch so we can reassemble them cleanly."""
    batch: list[tuple[int, str, int]] = []
    batch_tokens = 0
    for prod_index, texts in items:
        prod_tokens = sum(count_tokens(t or "") for t in texts)
        # If adding this product would overflow either limit, flush.
        if batch and (
            len(batch) + len(texts) > BULK_MAX_INPUTS
            or batch_tokens + prod_tokens > BULK_MAX_TOKENS
        ):
            yield batch
            batch = []
            batch_tokens = 0
        for slot, text in enumerate(texts):
            batch.append((prod_index, text, slot))
        batch_tokens += prod_tokens
    if batch:
        yield batch


def embed_products_bulk(triples: list[tuple[str, str, str]]) -> list[ProductVectors]:
    """Embed many products in as few API calls as possible.

    Input is a list of (identity_text, semantic_text, full_text). For each
    product we build [identity, semantic, *full_chunks], flatten across
    products under a token budget, send batched calls, then reassemble the
    vectors back per product. If any single API call fails, ONLY the
    products whose vectors were in that call are marked failed — earlier
    successful products keep their vectors.
    """
    if not triples:
        return []

    per_product_texts: list[list[str]] = []
    for identity, semantic, full in triples:
        full_chunks = _chunk_for_full(full or "")
        per_product_texts.append([identity or "", semantic or "", *full_chunks])

    results: list[ProductVectors] = [ProductVectors() for _ in triples]

    items = list(enumerate(per_product_texts))
    for batch in _plan_bulk_inputs(items):
        inputs = [text for (_, text, _) in batch]
        try:
            vectors, tokens = _embed_batch(inputs)
        except Exception as exc:
            for prod_index, _, _ in batch:
                results[prod_index].notes.append({"event": "embed_call_failed", "error": str(exc)})
            continue

        # Distribute the tokens roughly evenly across the products in this batch.
        n_products_in_batch = len({p for p, _, _ in batch}) or 1
        per_product_tokens = tokens // n_products_in_batch

        # Group vectors back by product.
        by_product: dict[int, list[list[float]]] = {}
        by_product_slot: dict[int, list[int]] = {}
        for (prod_index, _, slot), vec in zip(batch, vectors):
            by_product.setdefault(prod_index, []).append(vec)
            by_product_slot.setdefault(prod_index, []).append(slot)

        for prod_index, vecs in by_product.items():
            slots = by_product_slot[prod_index]
            result = results[prod_index]
            result.tokens_used += per_product_tokens
            for slot, vec in zip(slots, vecs):
                if slot == 0:
                    result.vec_identity = vec
                elif slot == 1:
                    result.vec_semantic = vec
                # slots >= 2 are full-text chunks; collect and pool below.
            chunk_vectors = [vec for slot, vec in zip(slots, vecs) if slot >= 2]
            if chunk_vectors:
                try:
                    result.vec_full = _mean_pool(chunk_vectors)
                except Exception as exc:
                    result.notes.append({"event": "full_pool_failed", "error": str(exc)})

    return results
