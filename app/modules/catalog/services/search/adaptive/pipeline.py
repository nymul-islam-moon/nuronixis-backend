"""End-to-end adaptive pipeline orchestrator.

Ties together the three adaptive services (classifier -> normalizer ->
embedder) into a single call surface the ingest flow can use.

Two entry points:

    process_row(prepared_row) -> ProcessedProduct
        For per-row / interactive use. Single row, three OpenAI calls at most
        (one classify=free, one normalize=1 LLM call per non-heavy tier or N
        chunk calls for heavy, one embed).

    process_batch(prepared_rows) -> list[ProcessedProduct]
        For CSV bulk upload. Normalization runs per-row (each row's LLM
        prompt varies by tier), but embedding uses embed_products_bulk so
        a 100-row CSV becomes 1-2 embedding calls total.

Every ProcessedProduct carries the final column values the caller writes
to the products table, plus normalization_status/notes and an aggregated
usage counter for cost logging.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.constants import NormalizationStatus
from app.modules.catalog.services.search.adaptive import classifier, embedder, normalizer


@dataclass
class ProcessedProduct:
    tier: str
    status: str                                # ok | partial | failed
    identity_text: str
    semantic_text: str
    full_text: str
    normalized_meta: dict[str, Any]
    vec_identity: list[float] | None
    vec_semantic: list[float] | None
    vec_full: list[float] | None
    product_type_synonyms: list[str] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    llm_usage: dict[str, int] = field(
        default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )
    embed_tokens: int = 0

    def is_savable(self) -> bool:
        """A product is savable if we have at least identity + semantic vectors.
        vec_full is nice to have but not required — semantic covers most queries."""
        return self.vec_identity is not None and self.vec_semantic is not None


def _combine_status(normalization_status: str, vectors) -> tuple[str, list[dict]]:
    """Roll the normalization status and the embedding outcome into a single
    Product.normalization_status value + collected notes."""
    notes = list(vectors.notes)
    if normalization_status == NormalizationStatus.FAILED:
        return "failed", notes

    if not vectors.complete:
        # A missing vec_full is only a warning; a missing identity or semantic is fatal.
        if vectors.vec_identity is None or vectors.vec_semantic is None:
            notes.append({"event": "critical_vector_missing"})
            return "failed", notes
        notes.append({"event": "vec_full_missing"})
        return "partial", notes

    return normalization_status, notes


def process_row(prepared_row: dict[str, Any]) -> ProcessedProduct:
    """Adaptive pipeline for a single prepared row."""
    classification = classifier.classify_row(prepared_row)
    norm = normalizer.normalize_row(prepared_row, classification.tier)
    vectors = embedder.embed_product(norm.identity_text, norm.semantic_text, norm.full_text)
    status, combined_notes = _combine_status(norm.status, vectors)

    all_notes: list[dict[str, Any]] = []
    all_notes.append({"event": "classified", "tier": classification.tier, "reasons": classification.reasons})
    all_notes.extend(norm.notes)
    all_notes.extend(combined_notes)

    return ProcessedProduct(
        tier=classification.tier,
        status=status,
        identity_text=norm.identity_text,
        semantic_text=norm.semantic_text,
        full_text=norm.full_text,
        normalized_meta=norm.normalized_meta,
        vec_identity=vectors.vec_identity,
        vec_semantic=vectors.vec_semantic,
        vec_full=vectors.vec_full,
        product_type_synonyms=norm.product_type_synonyms,
        notes=all_notes,
        llm_usage=norm.usage,
        embed_tokens=vectors.tokens_used,
    )


def process_batch(prepared_rows: list[dict[str, Any]]) -> list[ProcessedProduct]:
    """Adaptive pipeline for many rows. Normalizes per-row, embeds in bulk."""
    if not prepared_rows:
        return []

    classifications = classifier.classify_batch(prepared_rows)
    norms = [normalizer.normalize_row(row, cls.tier) for row, cls in zip(prepared_rows, classifications)]

    triples = [(n.identity_text, n.semantic_text, n.full_text) for n in norms]
    vectors_list = embedder.embed_products_bulk(triples)

    results: list[ProcessedProduct] = []
    for row, cls, norm, vectors in zip(prepared_rows, classifications, norms, vectors_list):
        status, combined_notes = _combine_status(norm.status, vectors)

        notes: list[dict[str, Any]] = []
        notes.append({"event": "classified", "tier": cls.tier, "reasons": cls.reasons})
        notes.extend(norm.notes)
        notes.extend(combined_notes)

        results.append(ProcessedProduct(
            tier=cls.tier,
            status=status,
            identity_text=norm.identity_text,
            semantic_text=norm.semantic_text,
            full_text=norm.full_text,
            normalized_meta=norm.normalized_meta,
            vec_identity=vectors.vec_identity,
            vec_semantic=vectors.vec_semantic,
            vec_full=vectors.vec_full,
            product_type_synonyms=norm.product_type_synonyms,
            notes=notes,
            llm_usage=norm.usage,
            embed_tokens=vectors.tokens_used,
        ))
    return results
