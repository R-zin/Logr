# syntax=docker/dockerfile:1
# Logr: the dashboard (built here), the API and scheduler, and Litestream for
# continuous backups, in one image that runs as a non-root user.
#
#   docker build -t logr .                                   # web only
#   docker build -t logr --build-arg LOGR_EXTRAS=web,sentry .  # with Sentry
#
# compose.yaml runs it four ways: web, scheduler, litestream and restore.
# See docs/DEPLOY.md ("Docker Compose") and docs/OPERATIONS.md.

ARG LITESTREAM_VERSION=0.5.19

# Litestream's binary is statically linked, so it runs on any Linux base.
FROM litestream/litestream:${LITESTREAM_VERSION} AS litestream

# --- the dashboard: a static export in web/out --------------------------------
FROM node:26-bookworm-slim AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# --- the app ----------------------------------------------------------------
FROM python:3.13-slim-bookworm
ARG LOGR_EXTRAS=web
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN groupadd --system --gid 10001 logr \
 && useradd --system --uid 10001 --gid logr --home-dir /app --no-create-home --shell /usr/sbin/nologin logr

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[${LOGR_EXTRAS}]" && rm -rf src build

COPY --from=litestream /usr/local/bin/litestream /usr/local/bin/litestream
COPY --from=web /src/web/out /app/web/out
COPY --chmod=0755 scripts/restore_drill.sh scripts/restore_check.py /app/scripts/

# /data is owned by the app user, so a new named volume mounted there is too.
RUN mkdir -p /data && chown logr:logr /data
ENV LOGR_DB=/data/logr.db
USER logr
EXPOSE 8000

# No curl in the image: Python checks the health endpoint (any non-200, or no
# answer, is unhealthy). Only meaningful for the web service.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"]

CMD ["logr", "serve", "--host", "0.0.0.0", "--port", "8000", "--static", "/app/web/out"]
