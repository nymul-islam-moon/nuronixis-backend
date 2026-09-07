import httpx

from app.core.database import SessionLocal
from app.shared import convo_log
from app.modules.pages.services import page_service
from app.modules.bot.services import conversation_logger


_MSG_CHAR_LIMIT = 1900  # Facebook Messenger hard limit is 2000; stay under it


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
    url = f"https://graph.facebook.com/v25.0/{page_id}/messages"
    chunks = _split_message(message_text)
    last_result: dict = {}

    for chunk in chunks:
        payload = {
            "recipient": {"id": recipient_psid},
            "messaging_type": "RESPONSE",
            "message": {"text": chunk},
        }
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(url, params={"access_token": access_token}, json=payload)
        except Exception as e:
            print(f"[SEND ERROR] to={recipient_psid} exception={e}", flush=True)
            return {"error": str(e)}

        if resp.status_code == 200:
            last_result = resp.json()
            print(f"[SEND OK] to={recipient_psid} message_id={last_result.get('message_id')}", flush=True)
            convo_log.record_outbound(chunk, kind="text")
            _log_outbound_if_enabled(page_id, recipient_psid, chunk)
            _decrement_message_count(page_id)
        else:
            print(f"[SEND ERROR] to={recipient_psid} status={resp.status_code} body={resp.text}", flush=True)
            convo_log.record_outbound(chunk, kind="text", extra={"send_error": resp.text, "status": resp.status_code})
            return {"error": resp.text}

    return last_result


def _log_outbound_if_enabled(meta_page_id: str, psid: str, text: str) -> None:
    """Resolve the Page from its Meta id and append the outbound reply to the
    per-page conversation log when the admin toggle is on. Uses a short-lived
    session because send_text_message is called from async contexts that may
    or may not have a live DB session."""
    db = SessionLocal()
    try:
        page = page_service.get_page_by_meta_id(db, meta_page_id)
        conversation_logger.log_outbound(page, psid, text)
    except Exception as exc:
        print(f"[CONV LOG] outbound resolve failed page_id={meta_page_id}: {exc}", flush=True)
    finally:
        db.close()


def _decrement_message_count(meta_page_id: str) -> None:
    """Decrement messages_remaining by 1 for the page after each successful
    outbound send. Handles the active→halted transition and LLM auto-disable
    when the balance hits 0. Uses its own short-lived session for the same
    reason as _log_outbound_if_enabled."""
    from app.modules.billing.repositories import page_account_repo
    db = SessionLocal()
    try:
        page = page_service.get_page_by_meta_id(db, meta_page_id)
        if page is not None:
            page_account_repo.decrement_message(db, page.id)
    except Exception as exc:
        print(f"[MSG DECREMENT] failed page_id={meta_page_id}: {exc}", flush=True)
    finally:
        db.close()
