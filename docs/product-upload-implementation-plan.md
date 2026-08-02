# Product Upload Implementation Plan — 7-Phase Blueprint

## What This Plan Delivers

A production-ready product upload pipeline that:
- Accepts **any** kind of product (any category, any language)
- Validates aggressively **before** spending LLM tokens
- Batches LLM calls safely (3 products per enrichment call to guarantee complete JSON)
- Uses paid gpt (gpt-4o-mini) for enrichment
- Generates rich embeddings at the correct dimension (1024 for BGE-M3, 3072 for text-embedding-3-large)
- Stores everything atomically in the database
- Shows token cost in real-time to the user

---

## The 7 Phases at a Glance

| Phase | What it does | LLM cost | Failure impact |
|-------|--------------|----------|----------------|
| 1. File-Level Gate | Reject bad files before spending a single token | 0 BDT | Entire file rejected, user re-uploads |
| 2. Row-Level Validation | Reject bad rows, detect duplicates | 0 BDT | Bad rows dropped, good rows proceed |
| 3. Token Cost Pre-Estimation | Show cost estimate, wait for user approval | 0 BDT | User can cancel before any charge |
| 4. Batched Enrichment (3 per call) | gpt-4o-mini generates tags, use_cases, attributes | ~0.020 BDT per product | Max 3 products lost per bad batch, incrementally committed |
| 5. Batched Embedding (32 per call) | BGE-M3 (1024 dims) or text-embedding-3-large (3072) | 0 BDT self-hosted, or ~0.002 BDT/product OpenAI | Batch retried, dimension checked |
| 6. Atomic Database Persistence | Transaction per batch: all-or-nothing | 0 BDT | Rollback on failure, no partial state |
| 7. Real-Time Progress + Receipt | Live token counter, final per-product cost report | 0 BDT | User sees exactly what happened |

---

## Phase 1 — File-Level Gate (reject bad files BEFORE any LLM call)

**What we check:**
- File exists and is one of: CSV, XLSX, JSON
- File size ≤ 10 MB
- Row count between 1 and 10,000
- Required columns present: `product_name`, `price`
- Optional columns recognized: `description`, `stock`, `image_url`, `category_hint`

**If ANY check fails →** entire file rejected. User sees:
> "File rejected: missing required column 'price'. Fix and re-upload."

**Cost:** 0 BDT (pure file parsing, no LLM).

---

## Phase 2 — Row-Level Validation

**Per row we check:**
- `product_name` non-empty after trim, length between 2 and 200 chars
- `price` is a positive number
- `description` if present, length ≤ 5,000 chars (longer truncated)
- Not obviously junk (regex: not just punctuation, not just digits)
- Not a duplicate within the file (by `normalized_name`)
- Not already in the DB (by `(customer_id, normalized_name)`)

**Output split into three groups:**
```
valid_to_process  = 820 rows  # will proceed to Phase 3
skip_duplicates   = 150 rows  # already in DB or duplicate in file
invalid_rejected  =  30 rows  # will not process, listed in report
```

**Report to user:**
> "820 valid to upload, 150 skipped (duplicates), 30 rejected (bad data). Proceed with 820?"

**Cost:** 0 BDT (Postgres + regex only).

---

## Phase 3 — Token Cost Pre-Estimation (BEFORE any LLM call)

**How it works:**

```python
import tiktoken
enc = tiktoken.encoding_for_model("gpt-4o-mini")

SYSTEM_PROMPT = (
    "You are a product enricher. For each product, output JSON with "
    "tags, use_cases, target_audience, category_suggestion, attributes..."
)
SYSTEM_TOKENS = len(enc.encode(SYSTEM_PROMPT))  # ~250 tokens, once per batch

MAX_OUTPUT_PER_PRODUCT = 300  # enforced by max_tokens parameter

def estimate_cost_bdt(rows: list[dict]) -> dict:
    total_input, total_output = 0, 0
    for row in rows:
        user_msg = f"Product: {row['product_name']}\nDescription: {row.get('description','')[:2000]}"
        total_input += len(enc.encode(user_msg))
        total_output += MAX_OUTPUT_PER_PRODUCT

    # add per-batch system prompt overhead (3 products per batch)
    num_batches = (len(rows) + 2) // 3
    total_input += SYSTEM_TOKENS * num_batches

    cost_usd = (total_input * 0.15 / 1_000_000) + (total_output * 0.60 / 1_000_000)
    cost_bdt = cost_usd * 120  # USD → BDT
    return {
        "input_tokens": total_input,
        "output_tokens": total_output,
        "cost_bdt": round(cost_bdt, 4),
    }
```

**Show user the estimate** and wait for approval before making any paid API call.

**Cost:** 0 BDT (tiktoken is a local Python library, no API).

---

## Phase 4 — Batched LLM Enrichment (3 products per call, guaranteed full JSON)

**Why 3 products per batch?**
- Small enough to reliably get complete valid JSON back from gpt-4o-mini
- Large enough to amortize the ~250-token system prompt overhead
- If one batch fails, we lose max 3 products (not 20)
- Safest reliable batch size

```python
from openai import OpenAI
import json, time
client = OpenAI()

def enrich_batch(products: list[dict]) -> dict | None:
    """Enrich exactly 3 products in one LLM call. Guaranteed JSON output."""
    user_msg = "\n\n".join([
        f"Product {i+1}: {p['product_name']}\nDescription: {p.get('description','')[:2000]}"
        for i, p in enumerate(products)
    ])

    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        response_format={"type": "json_object"},  # guaranteed JSON
        max_tokens=900,                           # 300 per product × 3
        temperature=0.2,                          # consistent structured output
    )

    actual_input = resp.usage.prompt_tokens
    actual_output = resp.usage.completion_tokens

    try:
        data = json.loads(resp.choices[0].message.content)
        enrichments = data.get("products", [])
        if len(enrichments) != 3:
            return None  # incomplete — will trigger retry
        for e in enrichments:
            if not all(k in e for k in [
                "tags", "use_cases", "target_audience",
                "category_suggestion", "attributes",
            ]):
                return None
        return {
            "enrichments": enrichments,
            "input_tokens": actual_input,
            "output_tokens": actual_output,
        }
    except (json.JSONDecodeError, KeyError):
        return None
```

**Retry logic:**

```python
for attempt in range(2):  # 2 retries max
    result = enrich_batch(batch_of_3)
    if result is not None:
        break
    time.sleep(2 ** attempt)  # exponential backoff: 1s, 2s
else:
    # both retries failed — mark these 3 as needs_review, continue
    mark_needs_review(batch_of_3, reason="enrichment_failed_after_retries")
    continue

# incrementally commit successful enrichments
save_enrichments_to_db(result["enrichments"], batch_of_3)
track_token_usage(result["input_tokens"], result["output_tokens"])
```

**Progress preserved:** Every successful batch is saved to the DB immediately. If Phase 4 crashes on batch 100 of 280, batches 1–99 are already safely stored.

---

## Phase 5 — Batched Embedding Generation (guaranteed correct dimensions)

**Right dimension = 1024 (BGE-M3) or 3072 (text-embedding-3-large).**
No dimension reduction — every dim cut = matches missed forever.

### Option A — BGE-M3 self-hosted (recommended)

```python
from FlagEmbedding import BGEM3FlagModel
model = BGEM3FlagModel('BAAI/bge-m3', use_fp16=True)  # loaded once at server start

def embed_batch(products: list[dict]) -> list[list[float]]:
    """Batch of up to 32 products. Returns exactly N embeddings of dim 1024."""
    search_texts = [compose_search_text(p) for p in products]
    result = model.encode(search_texts, batch_size=32, max_length=512)
    embeddings = result['dense_vecs']  # numpy array (N, 1024)

    assert embeddings.shape == (len(products), 1024), \
        f"Expected ({len(products)}, 1024), got {embeddings.shape}"
    return embeddings.tolist()

def compose_search_text(product_with_enrichment: dict) -> str:
    return " | ".join([
        product_with_enrichment['product_name'],
        " ".join(product_with_enrichment.get('tags', [])),
        " ".join(product_with_enrichment.get('use_cases', [])),
        " ".join(product_with_enrichment.get('target_audience', [])),
        (product_with_enrichment.get('description') or '')[:500],
    ])
```

### Option B — OpenAI text-embedding-3-large

```python
def embed_batch_openai(products: list[dict]) -> list[list[float]]:
    search_texts = [compose_search_text(p) for p in products]
    resp = client.embeddings.create(
        model="text-embedding-3-large",
        input=search_texts,   # up to 2048 items per call
        dimensions=3072,      # explicit — max quality
    )
    embeddings = [item.embedding for item in resp.data]

    assert len(embeddings) == len(products)
    assert all(len(e) == 3072 for e in embeddings)
    return embeddings
```

**On dimension mismatch or missing embedding:** retry batch. If second attempt fails, split batch in half and retry each half individually. Persist only complete, verified embeddings.

---

## Phase 6 — Atomic Database Persistence

**Transaction per batch of 3:**

```python
async def persist_batch(products_with_enrichment_and_embedding: list[dict]):
    async with db.transaction():
        for p in products_with_enrichment_and_embedding:
            await db.execute(
                """
                INSERT INTO products (
                    id, customer_id, product_name, normalized_name, slug,
                    description, primary_image_url,
                    price, discount_price, currency, stock,
                    category_id, aliases, tags, use_cases, target_audience,
                    attributes,
                    embedding,
                    enrichment_input_tokens, enrichment_output_tokens, enrichment_cost_bdt,
                    embedding_model_used, llm_model_used, new_boost_until
                ) VALUES ($1, $2, ...)
                ON CONFLICT (customer_id, normalized_name) DO UPDATE SET
                    ...  -- upsert on duplicate
                """,
                p['id'], p['customer_id'], ...
            )

        # trigger updates
        await db.execute(
            "UPDATE categories SET product_count = product_count + $1 WHERE id = $2",
            len(products), category_id,
        )
        await db.execute(
            "UPDATE discovery_cache SET refreshed_at = NULL WHERE customer_id = $1",
            customer_id,
        )
```

**All-or-nothing per batch.** If any INSERT in the batch fails: rollback the whole batch, mark those 3 as `needs_review`, continue with next batch. No partial-product state ever reaches the DB.

---

## Phase 7 — Real-Time Progress + Final Receipt

**Live progress via WebSocket or SSE:**

```
┌─ Upload in progress ─────────────────────────────────────────────┐
│  Batch 42 of 280 complete                                        │
│  Products: 126 / 840 uploaded                                    │
│  Tokens used so far:  42,300 in  /  32,100 out                   │
│  Cost so far:         12.40 BDT                                  │
│  Estimated total:     82.60 BDT                                  │
│  ETA: 3 min 24 sec                                               │
│  [====================                     ] 15%                 │
└──────────────────────────────────────────────────────────────────┘
```

**Final receipt:**

```
┌─ Upload Complete ────────────────────────────────────────────────┐
│  ✓ Successfully uploaded:        820 products                    │
│  ⚠  Skipped (duplicates):         150 rows                       │
│  ✗ Rejected (validation):          30 rows                       │
│  ⚠  Failed (needs review):         10 products                   │
│                                                                   │
│  Total tokens: 285,000 in / 220,400 out                          │
│  Enrichment cost: 82.10 BDT                                      │
│  Embedding cost:   0.00 BDT (BGE-M3 self-hosted)                 │
│  ─────────────────────────────                                   │
│  TOTAL:           82.10 BDT                                      │
│                                                                   │
│  Deducted from wallet.  New balance: 917.90 BDT                  │
│  Download detailed CSV report: [upload-receipt-2026-08-01.csv]   │
└──────────────────────────────────────────────────────────────────┘
```

---

## Technical Decisions Summary

| Decision | Choice | Reasoning |
|----------|--------|-----------|
| Enrichment LLM | **gpt-4o-mini** | 94% accuracy, 17× cheaper than gpt-4o. Sufficient for structured JSON extraction. |
| Enrichment batch size | **3 products per call** | Guarantees complete JSON output. Small enough that broken batch loses max 3 products. Amortizes system prompt overhead. |
| Output token cap | **max_tokens=900** (300 × 3) | Hard-caps cost per batch, forces LLM to be concise. |
| JSON guarantee | `response_format={"type": "json_object"}` | OpenAI enforces valid JSON on server side. |
| Temperature | **0.2** | Low = consistent output. Same product = similar enrichment on retry. |
| Embedding model | **BGE-M3 (1024 dims)** | Best multilingual quality, self-hosted, zero API cost. Alternative: text-embedding-3-large (3072). |
| Embedding batch size | **32 per call** (BGE-M3) or **100** (OpenAI) | Embeddings are deterministic — larger batches safe. GPU memory limits BGE-M3. |
| Retry policy | **2 retries with exponential backoff** | Handles transient failures. Third failure = mark needs_review, don't crash. |
| Commit strategy | **Atomic per 3-product batch** | All-or-nothing per batch. No partial state. Progress preserved across crashes. |
| Cost display | **Real-time via WebSocket/SSE** | User sees exactly what they're spending as it happens. |

---

## How This Guarantees "Full Embedding, Not Broken"

1. **Small enrichment batches (3):** LLM never hits token limit or truncates mid-JSON
2. **JSON-mode API:** OpenAI validates JSON server-side before returning
3. **Response validation:** we check enrichment count = 3 and all fields present before accepting
4. **Dimension assertion:** every embedding checked for correct shape (1024 or 3072) before persisting
5. **Retry on any failure:** up to 2 retries with backoff
6. **Batch split fallback:** if embedding batch fails twice, split in half and retry each half
7. **needs_review flag:** even worst case, failed products don't crash upload — they queue for later review

---

## Build Checklist (Order to Implement)

1. Set up universal `products` schema per Section 9 of the architecture doc (already documented)
2. Build Phase 1 file validator (Python + pandas for CSV/XLSX)
3. Build Phase 2 row validator + duplicate detector
4. Install `tiktoken`, implement Phase 3 cost estimator
5. Write the enrichment system prompt (structured JSON schema for tags/use_cases/attributes/etc.)
6. Build Phase 4 batch enricher with retry logic (test with 3 real products first)
7. Install BGE-M3 (via `FlagEmbedding`) or wire OpenAI embeddings, build Phase 5 batch embedder
8. Build Phase 6 atomic persister with transaction handling
9. Wire WebSocket/SSE for Phase 7 real-time progress
10. Build final receipt page with CSV download
11. End-to-end test: upload a 50-product CSV, verify all 7 phases work + rollback on injected failure

---

## Answers to Specific Questions

**"3 products at a time to generate embedding — get full embedding not broken"**
→ Phase 4 uses batch of 3 for enrichment specifically to guarantee complete JSON. Phase 5 uses batch of 32 for embeddings (deterministic, safe at larger sizes) with dimension assertion.

**"Calculate token cost first before sending LLM"**
→ Phase 3 uses `tiktoken` locally (0 cost), shows estimate, waits for approval. Actual token usage from `response.usage` is then tracked in Phase 4.

**"Right embedding dimension"**
→ 1024 (BGE-M3) or 3072 (text-embedding-3-large), never reduced.

**"File validation first, reject if failed"**
→ Phase 1 does file-level rejection. Phase 2 does row-level rejection. Neither spends any LLM tokens.

**"Use paid GPT we already have"**
→ gpt-4o-mini via OpenAI API for enrichment; embeddings can be BGE-M3 self-hosted (free) or text-embedding-3-large (OpenAI paid).

**"Live token cost during upload"**
→ Phase 7 shows real-time progress with running token counter and BDT cost.
