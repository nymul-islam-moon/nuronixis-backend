"""Google OAuth + Google Sheets REST calls (no SDK; plain httpx).

Scope is drive.file: the app may only open spreadsheets it created in the connected account, never the
rest of the user's Drive. Tokens are never logged.

- auth_url(state)                → Google's consent screen
- exchange_code(code)            → {"refresh_token", "access_token", "email"}
- access_token(refresh_token)    → a short-lived access token (cached in memory until it expires)
- create_spreadsheet(title, tabs)→ {"id", "url", "tabs": {title: sheetId}}
- tab_ids / batch_get / batch_update / append_values
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time
from urllib.parse import urlencode

import httpx
import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

SCOPES = "openid email https://www.googleapis.com/auth/drive.file"
_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"
_REVOKE = "https://oauth2.googleapis.com/revoke"
_SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
TIMEOUT = 30.0
STATE_TTL_SECONDS = 600
_STATE_PREFIX = "google_oauth_state:"


class GoogleError(Exception):
    """A Google call failed. `revoked` = the connection no longer works (reconnect needed)."""

    def __init__(self, message: str, status: int | None = None, revoked: bool = False):
        super().__init__(message)
        self.status = status
        self.revoked = revoked


def configured() -> bool:
    return bool(settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET
                and settings.GOOGLE_OAUTH_REDIRECT_URI)


# ── OAuth state (Redis, single use) ────────────────────────────────────────────────────────

_redis_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                             socket_timeout=2, socket_connect_timeout=2)
    return _redis_client


def create_state(owner: dict) -> str:
    """owner: {"page_id": ...} or {"admin": true}."""
    state = secrets.token_urlsafe(32)
    _redis().set(f"{_STATE_PREFIX}{state}", json.dumps(owner), ex=STATE_TTL_SECONDS)
    return state


def consume_state(state: str | None) -> dict | None:
    if not state:
        return None
    raw = _redis().getdel(f"{_STATE_PREFIX}{state}")
    return json.loads(raw) if raw else None


# ── OAuth ───────────────────────────────────────────────────────────────────────────────

def auth_url(state: str) -> str:
    return f"{_AUTH}?" + urlencode({
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID, "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
        "response_type": "code", "scope": SCOPES, "state": state,
        "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
    })


def _email_from_id_token(id_token: str | None) -> str | None:
    """The id_token came straight from Google's token endpoint over TLS, so its payload is read as is."""
    if not id_token:
        return None
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email")
    except Exception:  # noqa: BLE001
        return None


def exchange_code(code: str) -> dict:
    r = httpx.post(_TOKEN, timeout=TIMEOUT, data={
        "code": code, "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
        "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
        "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI, "grant_type": "authorization_code",
    })
    if r.status_code != 200:
        raise GoogleError(f"Google sign-in failed ({r.status_code}).", r.status_code)
    body = r.json()
    if not body.get("refresh_token"):
        raise GoogleError("Google did not give offline access. Please connect again.")
    if "drive.file" not in (body.get("scope") or ""):
        raise GoogleError("Google Sheet access was not allowed. Please connect again and allow it.")
    return {"refresh_token": body["refresh_token"], "access_token": body.get("access_token"),
            "email": _email_from_id_token(body.get("id_token"))}


_cache: dict[str, tuple[str, float]] = {}
_cache_lock = threading.Lock()


def access_token(refresh_token: str) -> str:
    key = refresh_token[-16:]
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[1] > time.monotonic() + 60:
            return hit[0]
    r = httpx.post(_TOKEN, timeout=TIMEOUT, data={
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID, "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    })
    if r.status_code != 200:
        revoked = r.status_code in (400, 401) and "invalid_grant" in r.text
        raise GoogleError("The Google connection stopped working. Please connect Google Sheet again."
                          if revoked else f"Google sign-in failed ({r.status_code}).", r.status_code, revoked)
    body = r.json()
    with _cache_lock:
        _cache[key] = (body["access_token"], time.monotonic() + int(body.get("expires_in", 3600)))
    return body["access_token"]


def revoke(refresh_token: str) -> None:
    try:
        httpx.post(_REVOKE, timeout=TIMEOUT, data={"token": refresh_token})
    except Exception:  # noqa: BLE001 — disconnecting must work even when Google is unreachable
        pass


# ── Sheets ─────────────────────────────────────────────────────────────────────────────

def _call(method: str, url: str, token: str, **kw) -> dict:
    try:
        r = httpx.request(method, url, timeout=TIMEOUT, headers={"Authorization": f"Bearer {token}"}, **kw)
    except httpx.HTTPError as exc:
        raise GoogleError(f"Google Sheets could not be reached ({type(exc).__name__}).") from exc
    if r.status_code >= 400:
        detail = ""
        try:
            detail = r.json().get("error", {}).get("message", "")
        except Exception:  # noqa: BLE001
            pass
        gone = r.status_code == 404 or (r.status_code == 403 and "permission" in detail.lower())
        raise GoogleError(f"Google Sheets error {r.status_code}: {detail[:200]}".strip(), r.status_code, revoked=gone)
    return r.json() if r.content else {}


def create_spreadsheet(token: str, title: str, tabs: list[tuple[str, list[str]]]) -> dict:
    """tabs: [(title, header row)]. Header rows are bold and frozen."""
    body = {"properties": {"title": title}, "sheets": [
        {"properties": {"title": t, "index": i, "gridProperties": {"frozenRowCount": 1}},
         "data": [{"startRow": 0, "startColumn": 0, "rowData": [{"values": [
             {"userEnteredValue": {"stringValue": h}, "userEnteredFormat": {"textFormat": {"bold": True}}}
             for h in header]}]}]}
        for i, (t, header) in enumerate(tabs)]}
    out = _call("POST", _SHEETS, token, json=body)
    return {"id": out["spreadsheetId"], "url": out.get("spreadsheetUrl"),
            "tabs": {s["properties"]["title"]: s["properties"]["sheetId"] for s in out.get("sheets", [])}}


def tab_ids(token: str, spreadsheet_id: str) -> dict:
    out = _call("GET", f"{_SHEETS}/{spreadsheet_id}", token, params={"fields": "sheets.properties(sheetId,title)"})
    return {s["properties"]["title"]: s["properties"]["sheetId"] for s in out.get("sheets", [])}


def sheet_info(token: str, spreadsheet_id: str) -> dict:
    """{tab title: {"id": sheetId, "styled": has alternating colors}} in one call."""
    out = _call("GET", f"{_SHEETS}/{spreadsheet_id}", token,
                params={"fields": "sheets(properties(sheetId,title),bandedRanges(bandedRangeId))"})
    return {s["properties"]["title"]: {"id": s["properties"]["sheetId"], "styled": bool(s.get("bandedRanges"))}
            for s in out.get("sheets", [])}


def batch_get(token: str, spreadsheet_id: str, ranges: list[str]) -> list[list[list[str]]]:
    """Values of each range (rows of cells), in the same order as `ranges`."""
    out = _call("GET", f"{_SHEETS}/{spreadsheet_id}/values:batchGet", token,
                params=[("ranges", r) for r in ranges] + [("valueRenderOption", "FORMATTED_VALUE")])
    return [vr.get("values", []) for vr in out.get("valueRanges", [])]


def batch_update(token: str, spreadsheet_id: str, requests: list[dict]) -> dict:
    if not requests:
        return {}
    return _call("POST", f"{_SHEETS}/{spreadsheet_id}:batchUpdate", token, json={"requests": requests})


def append_values(token: str, spreadsheet_id: str, tab: str, rows: list[list]) -> dict:
    if not rows:
        return {}
    return _call("POST", f"{_SHEETS}/{spreadsheet_id}/values/{tab}!A1:append", token,
                 params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json={"values": rows})
