FROM python:3.12-slim

# uv — fast Python installer/resolver (replaces pip).
# Copies the prebuilt `uv` and `uvx` binaries from Astral's distroless image.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY requirements.txt .
RUN uv pip install --system --no-cache -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
