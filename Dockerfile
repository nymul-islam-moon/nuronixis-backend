FROM python:3.12.16-slim

# uv — fast Python installer/resolver (replaces pip).
# Copies the prebuilt `uv` and `uvx` binaries from Astral's distroless image.
# Pinned (N8) so every build uses the same installer.
COPY --from=ghcr.io/astral-sh/uv:0.8.17 /uv /uvx /bin/

WORKDIR /app

# requirements.txt is the fully pinned lock generated from requirements.in:
#   uv pip compile requirements.in --python-version 3.12 -o requirements.txt
COPY requirements.txt .
RUN uv pip install --system --no-cache -r requirements.txt

COPY . .

EXPOSE 8000

# N48 — nginx sets X-Forwarded-For to the real visitor IP (from Cloudflare's
# CF-Connecting-IP). "*" is safe ONLY because docker-compose publishes :8000 on
# 127.0.0.1 (BACKEND_BIND_ADDR), so nginx is the only thing that can reach it.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
