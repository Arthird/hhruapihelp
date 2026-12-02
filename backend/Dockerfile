FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates nodejs npm \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY doc_preparing/package.json doc_preparing/package-lock.json /app/doc_preparing/
RUN cd /app/doc_preparing && npm install --omit=dev --no-audit --no-fund

COPY backend /app/backend
COPY prompts /app/prompts
COPY doc_preparing/add_links.mjs /app/doc_preparing/add_links.mjs
COPY doc_preparing/output/openapi.md /app/doc_preparing/output/openapi.md

RUN addgroup --system app && adduser --system --ingroup app app \
    && chown -R app:app /app

USER app

EXPOSE 8000

CMD ["sh", "-c", "alembic -c /app/backend/alembic.ini upgrade head && uvicorn backend.app.main:app --host 0.0.0.0 --port 8000"]
