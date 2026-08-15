"""Single OpenAI entry point.

Every OpenAI call in the app goes through this module. Callers use
`get_client()` and then invoke the SDK as usual (`.chat.completions.create`,
`.embeddings.create`, etc.).

Why route through here:
- Connection pooling — one shared HTTP client instead of per-caller instances.
- Single choke point for the S9.M3 circuit breaker (timeouts > 2s / 3 errors
  → 60s open) — the breaker will wrap the client returned here.
- Single choke point for IntentCache (exact + embedding) — the classify path
  will consult the cache before/after client calls, all from one place.
"""
import os

from openai import OpenAI

_client: OpenAI | None = None


def get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))
    return _client
