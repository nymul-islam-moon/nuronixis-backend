import os
from datetime import datetime
from uuid import uuid4

import httpx

# Bind-mounted to ./backend/media on the host (see docker-compose.yml) so
# downloaded images survive container deletion / `docker compose down -v`.
MEDIA_ROOT = "/app/media"

_EXTENSION_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


async def save_image(image_url: str, sender_psid: str) -> str | None:
    """Download a Messenger image attachment and save it under
    MEDIA_ROOT/{sender_psid}/. Returns the saved file path, or None on error."""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.get(image_url)
        resp.raise_for_status()

        content_type = resp.headers.get("content-type", "").split(";")[0].strip()
        ext = _EXTENSION_BY_CONTENT_TYPE.get(content_type, ".jpg")

        directory = f"{MEDIA_ROOT}/{sender_psid}/"
        os.makedirs(directory, exist_ok=True)

        filename = f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{uuid4().hex[:8]}{ext}"
        path = os.path.join(directory, filename)

        with open(path, "wb") as f:
            f.write(resp.content)

        print(f"[IMAGE SAVED] psid={sender_psid} file={path}", flush=True)
        return path
    except Exception as e:
        print(f"[IMAGE DOWNLOAD ERROR] psid={sender_psid} reason={e}", flush=True)
        return None
