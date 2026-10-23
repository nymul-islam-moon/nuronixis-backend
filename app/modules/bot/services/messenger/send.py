import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

from app.core.database import SessionLocal
from app.integrations.meta_graph import _graph_url, describe_token_error, is_fatal_token_error, meta_error_info
from app.modules.pages.services import page_service
from app.modules.bot.services import conversation_logger, tester_context
from app.shared.log_redact import mask_psid


# Replies sent while this is set do not use a package credit (off-topic answers to
# noisy customers: the Page should not pay for them).
_free_reply: ContextVar[bool] = ContextVar("free_reply", default=False)


@contextmanager
def free_replies():
    token = _free_reply.set(True)
    try:
        yield
    finally:
        _free_reply.reset(token)


_MSG_CHAR_LIMIT = 1900  # Facebook Messenger hard limit is 2000; stay under it

# S16 — one keep-alive client per event loop instead of a new client (and TLS
# handshake) per chunk. httpx clients are bound to the loop they were created
# on; the ARQ worker and the API each run one long-lived loop, so this is one
# client per process in practice.
_client: httpx.AsyncClient | None = None
_client_loop = None

# Transient failures worth retrying: network errors, rate limiting, 5xx.
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_RETRY_DELAYS = (0.5, 1.5)  # seconds before attempt 2 and 3


def _get_client() -> httpx.AsyncClient:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client_loop is not loop or _client.is_closed:
        _client = httpx.AsyncClient(timeout=15)
        _client_loop = loop
    return _client


async def _post_with_retry(url: str, access_token: str, payload: dict):
    """POST to the Send API, retrying transient failures. Returns the last
    response; re-raises the last network error if every attempt failed."""
    last_exc: Exception | None = None
    for attempt in range(len(_RETRY_DELAYS) + 1):
        if attempt:
            await asyncio.sleep(_RETRY_DELAYS[attempt - 1])
        try:
            resp = await _get_client().post(url, params={"access_token": access_token}, json=payload)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = exc
            print(f"[SEND RETRY] attempt={attempt + 1} network error: {exc}", flush=True)
            continue
        if resp.status_code in _RETRY_STATUSES and attempt < len(_RETRY_DELAYS):
            print(f"[SEND RETRY] attempt={attempt + 1} status={resp.status_code}", flush=True)
            continue
        return resp
    raise last_exc  # every attempt was a network error


async def send_typing_indicator(recipient_psid: str, meta_page_id: str, access_token: str) -> None:
    """Show "typing…" to the customer while their messages are being collected.
    Best effort: a failure here never matters. Not a message, so no credit."""
    if tester_context.active() or not access_token:
        return
    try:
        await _get_client().post(
            _graph_url(f"{meta_page_id}/messages"), params={"access_token": access_token},
            json={"recipient": {"id": recipient_psid}, "sender_action": "typing_on"},
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[TYPING] failed: {type(exc).__name__}", flush=True)


def _split_message(text: str) -> list[str]:
    """Split text into chunks that fit within Facebook's 2000-char message limit.
    Splits on newlines first, then falls back to hard cut at the limit."""
    if len(text) <= _MSG_CHAR_LIMIT:
        return [text]
    chunks = []
    current = ""
    for line in text.split("\n"):
        candidate = (current + "\n" + line).lstrip("\n")
        if len(candidate) <= _MSG_CHAR_LIMIT:
            current = candidate
        else:
            if current:
                chunks.append(current)
            # If a single line exceeds the limit, hard-cut it
            while len(line) > _MSG_CHAR_LIMIT:
                chunks.append(line[:_MSG_CHAR_LIMIT])
                line = line[_MSG_CHAR_LIMIT:]
            current = line
    if current:
        chunks.append(current)
    return chunks or [text[:_MSG_CHAR_LIMIT]]


async def send_text_message(recipient_psid: str, message_text: str, page_id: str, access_token: str) -> dict:
    """Send a text message to a Messenger user via the Send API, using the
    page credentials resolved from the DB for the page that received the event.
    Messages longer than 1900 chars are automatically split into multiple sends."""
    if tester_context.active():
        # Bot Tester dry run: hand the reply back to the caller — nothing goes to
        # Meta, no credit is charged, nothing is logged.
        tester_context.capture_reply(message_text)
        return {"message_id": "tester-dry-run"}
    url = _graph_url(f"{page_id}/messages")
    chunks = _split_message(message_text)
    last_result: dict = {}
    charged = False  # one message credit per reply, however many chunks it needs

    for chunk in chunks:
        payload = {
            "recipient": {"id": recipient_psid},
            "messaging_type": "RESPONSE",
            "message": {"text": chunk},
        }
        try:
            resp = await _post_with_retry(url, access_token, payload)
        except Exception as e:
            print(f"[SEND ERROR] to={mask_psid(recipient_psid)} exception={e}", flush=True)
            return {"error": str(e)}

        if resp.status_code == 200:
            last_result = resp.json()
            print(f"[SEND OK] to={mask_psid(recipient_psid)} message_id={last_result.get('message_id')}", flush=True)
            _log_outbound_if_enabled(page_id, recipient_psid, chunk)
            if not charged:
                if not _free_reply.get():
                    _decrement_message_count(page_id)
                charged = True
        else:
            print(f"[SEND ERROR] to={mask_psid(recipient_psid)} status={resp.status_code} body={resp.text}", flush=True)
            info = meta_error_info(resp)
            if is_fatal_token_error(info["code"]):
                page_service.mark_meta_disconnected(page_id, describe_token_error(info["code"], info["subcode"]))
            return {"error": resp.text}

    return last_result


def _log_outbound_if_enabled(meta_page_id: str, psid: str, text: str) -> None:
    """Resolve the Page from its Meta id and append the outbound reply to the
    per-page conversation log when the admin toggle is on. Uses a short-lived
    session because send_text_message is called from async contexts that may
    or may not have a live DB session."""
    try:
        page = page_service.get_page_ref_by_meta_id(meta_page_id)
        conversation_logger.log_outbound(page, psid, text)
    except Exception as exc:
        print(f"[CONV LOG] outbound resolve failed page_id={meta_page_id}: {exc}", flush=True)


def _decrement_message_count(meta_page_id: str) -> None:
    """Decrement messages_remaining by 1 for the page after a reply's first
    successful chunk (a reply costs one credit however many chunks it takes). Handles the active→halted transition and LLM auto-disable
    when the balance hits 0. Uses its own short-lived session for the same
    reason as _log_outbound_if_enabled."""
    from app.modules.billing.repositories import page_account_repo
    page = page_service.get_page_ref_by_meta_id(meta_page_id)
    if page is None:
        return
    db = SessionLocal()
    try:
        page_account_repo.decrement_message(db, page.id)
    except Exception as exc:
        print(f"[MSG DECREMENT] failed page_id={meta_page_id}: {exc}", flush=True)
    finally:
        db.close()
