# Voucher Verification web app: React UI + FastAPI + headless Chromium (Playwright).
# Built and run by Render (see render.yaml). Everything that must survive a
# redeploy (database, user accounts, downloaded supportings, reports, logs)
# lives under STORAGE_DIR=/data, which Render mounts as a persistent disk.

# ---------- 1. Build the UI ----------
FROM node:22-slim AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---------- 2. App image ----------
FROM python:3.13.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    STORAGE_DIR=/data \
    ERP_HEADLESS=true

WORKDIR /app

COPY requirements.txt .
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY . .
COPY --from=ui /ui/dist ./frontend/dist

EXPOSE 10000

# ONE worker on purpose: the run queue lives in this process, and runs must go
# one at a time against iERP. Never scale this service beyond 1 instance.
CMD ["sh", "-c", "uvicorn api.server:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1 --proxy-headers"]
