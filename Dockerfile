# Copyright (c) 2026 Brendan Bank
# SPDX-License-Identifier: BSD-2-Clause

# Unified atrium image. Builds the SPA, builds the Python venv, and
# ships a slim runtime that serves both:
#   /api routes  → FastAPI handlers
#   everything else → built SPA mounted via Starlette StaticFiles
#
# Built from the repo root so a single COPY can reach backend/ and
# frontend/. Published to ghcr.io/<owner>/atrium.
#
# Stages:
#   frontend-builder — node + pnpm, runs `pnpm build` → /app/dist
#   backend-base     — python:3.13-slim + apt deps + uv
#   backend-builder  — uv sync --no-dev into /opt/venv
#   dev              — uv sync with dev deps; expects bind-mounted source
#   runtime          — final image: venv + backend src + built dist

# ---- frontend-base ----
FROM node:26-alpine AS frontend-base
WORKDIR /app
# Install pnpm via npm rather than corepack. Corepack is deprecated and
# was unbundled in Node 25 (``corepack enable`` fails with not-found
# on node:26-alpine too), so going through npm is the route that keeps
# working when the base moves forward.
RUN npm install -g pnpm@10.33.1

# ---- frontend-dev ----
# Used by docker-compose.dev.yml's web service. The frontend tree is
# bind-mounted at runtime; the COPY + install here populates
# /app/node_modules so the named volume gets seeded on first up.
FROM frontend-base AS frontend-dev
COPY frontend/package.json frontend/pnpm-lock.yaml* ./
RUN pnpm install --frozen-lockfile 2>/dev/null || pnpm install
COPY frontend/ ./
EXPOSE 5173
CMD ["pnpm", "dev", "--host", "0.0.0.0", "--port", "5173"]

# ---- frontend-builder ----
FROM frontend-base AS frontend-builder
COPY frontend/package.json frontend/pnpm-lock.yaml* ./
RUN pnpm install --frozen-lockfile 2>/dev/null || pnpm install
COPY frontend/ ./
# SPA calls /api/... — atrium mounts every JSON route under /api so
# the un-prefixed URL space (e.g. /admin/audit) is owned by the SPA
# router. Same origin as the API, no rewrite needed.
ARG VITE_API_BASE_URL="/api"
ARG VITE_DEFAULT_LANGUAGE=en
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL} \
    VITE_DEFAULT_LANGUAGE=${VITE_DEFAULT_LANGUAGE}
RUN pnpm build

# ---- backend-base ----
FROM python:3.13-slim AS backend-base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"
WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    build-essential default-libmysqlclient-dev pkg-config curl \
 && rm -rf /var/lib/apt/lists/*

RUN pip install uv

# ---- backend-builder ----
FROM backend-base AS backend-builder
COPY backend/pyproject.toml backend/uv.lock* ./
RUN uv sync --frozen --no-dev 2>/dev/null || uv sync --no-dev

# ---- dev ----
# Used by docker-compose.dev.yml. Backend source is bind-mounted at
# runtime; the COPY here is just so the image is standalone-runnable.
FROM backend-base AS dev
COPY backend/pyproject.toml backend/uv.lock* ./
RUN uv sync 2>/dev/null || uv sync
COPY backend/ .
# Same build stamp as the runtime stage — see the comment there. The
# dev stack bind-mounts the source over /app, but the ENV survives, so
# ``GET /api/version`` reports the working tree's git state too.
ARG ATRIUM_VERSION=""
ARG ATRIUM_COMMIT=""
ENV ATRIUM_VERSION=${ATRIUM_VERSION} \
    ATRIUM_COMMIT=${ATRIUM_COMMIT}
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]

# ---- runtime ----
FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    ATRIUM_STATIC_DIR=/opt/atrium/static
WORKDIR /app

# Apply Debian security updates on every build so the published image
# picks up deb13 point releases (krb5, systemd, libcap, libnghttp2,
# etc.) without waiting for the base ``python:3.13-slim`` tag to
# refresh. Trivy on this repo and on downstream consumers
# (atrium-pa, etc.) was firing on every published image until this
# was added — see milestone "Security alerts (May 2026)".
#
# ``APT_REFRESH`` is a cache-buster, not a setting. BuildKit keys a
# ``RUN`` on its expanded command string plus its parent layer, and
# neither changes when Debian publishes a point release — so a warm
# ``type=gha`` cache restores a weeks-old ``apt-get upgrade`` layer
# and republishes the same stale packages while looking like it
# worked (issue #239). ``publish-images.yml`` and ``security.yml``
# feed today's UTC date, so the upgrade re-runs at most once a day
# per cache scope; local builds keep the default and stay cached.
# The expensive layers (pnpm build, uv sync) are in other stages and
# are unaffected.
ARG APT_REFRESH=static
RUN echo "apt refresh marker: ${APT_REFRESH}" \
 && apt-get update \
 && apt-get -y upgrade \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 1000 app \
 && useradd --system --uid 1000 --gid app --create-home --home-dir /home/app app

COPY --from=backend-builder --chown=app:app /opt/venv /opt/venv
# Strip pip + setuptools from the project venv AND from the system
# Python that ``python:3.13-slim`` ships. Neither is needed at
# runtime (uv produces the venv, uvicorn runs from it) and both were
# the source of recurring Trivy alerts:
#   CVE-2026-3219 + CVE-2026-6357  (pip pre-26.1)
#   CVE-2025-47273                 (setuptools pre-78.1.1)
# Direct ``rm`` is more reliable than ``pip uninstall pip`` — the
# latter is fragile when pip is removing itself.
RUN rm -rf /opt/venv/lib/python*/site-packages/pip* \
           /opt/venv/lib/python*/site-packages/setuptools* \
           /opt/venv/lib/python*/site-packages/pkg_resources* \
           /opt/venv/lib/python*/site-packages/_distutils_hack* \
           /opt/venv/lib/python*/site-packages/distutils-precedence.pth \
           /opt/venv/bin/pip* \
           /usr/local/lib/python*/site-packages/pip* \
           /usr/local/lib/python*/site-packages/setuptools* \
           /usr/local/lib/python*/site-packages/pkg_resources* \
           /usr/local/lib/python*/site-packages/_distutils_hack* \
           /usr/local/lib/python*/site-packages/distutils-precedence.pth \
           /usr/local/bin/pip*
COPY --chown=app:app backend/ .
# Built SPA dist — FastAPI mounts this at / via SPAStaticFiles.
COPY --from=frontend-builder --chown=app:app /app/dist /opt/atrium/static

# Build stamp. ``GET /api/version`` reads these and the SPA renders
# them in the user menu, so an operator can tell which atrium a
# deployment is running without exec-ing into the container.
#
# ``ATRIUM_VERSION`` is the git tag, verbatim (``v0.29.1``);
# ``ATRIUM_COMMIT`` is the sha. An untagged build leaves the version
# empty and reports the commit alone. Both are empty on an unstamped local build — the
# endpoint then falls back to the pyproject version.
#
# Deliberately the last layers before USER: a build-arg change
# invalidates everything after it, and every expensive layer (apt,
# venv copy, SPA copy) is above this point. As ``ENV`` they are
# inherited by host images built ``FROM`` this one, which is how
# ``/api/version`` can report both layers from one place.
ARG ATRIUM_VERSION=""
ARG ATRIUM_COMMIT=""
ENV ATRIUM_VERSION=${ATRIUM_VERSION} \
    ATRIUM_COMMIT=${ATRIUM_COMMIT}

USER app

# uvicorn takes the client address from X-Forwarded-For only when the
# TCP peer is in this list. The default (127.0.0.1) never matches the
# proxy container, so every request looked like it came from the proxy
# and the per-IP auth rate limits became one bucket shared by all
# users. The proxy reaches the API over a private Docker network; set
# FORWARDED_ALLOW_IPS to your proxy's address to narrow this further.
ENV FORWARDED_ALLOW_IPS="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://localhost:8000/api/healthz || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
