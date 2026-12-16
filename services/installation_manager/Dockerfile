# syntax=docker/dockerfile:1.9

# ---------- Сборка фронтенда ----------
FROM node:20-alpine AS frontend

WORKDIR /frontend
COPY services/installation_manager/frontend/package.json ./
RUN npm install
COPY services/installation_manager/frontend/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.9.7 AS uv

FROM python:3.13-slim AS backend-deps

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY scripts/release/cli/pyproject.toml ./scripts/release/cli/pyproject.toml
COPY contracts/pyproject.toml ./contracts/pyproject.toml
COPY dvt_extension_api/pyproject.toml ./dvt_extension_api/pyproject.toml

RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv,id=uv-cache-py3.13 \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    uv sync --locked --only-group installation-manager

# ---------- Бэкенд ----------
FROM python:3.13-slim AS runner

COPY docker/apt/configure-debian-mirrors.sh /usr/local/bin/configure-debian-mirrors
RUN sh /usr/local/bin/configure-debian-mirrors

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1

# Docker CLI + Compose plugin
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg \
    | gpg --dearmor -o /etc/apt/keyrings/docker.gpg \
    && chmod a+r /etc/apt/keyrings/docker.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
    https://download.docker.com/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin docker-buildx-plugin \
    && apt-get purge -y gnupg \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Keep dependencies outside the /app bind mount used by the dev Compose stack.
COPY --from=backend-deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY core /app/core
COPY pyproject.toml /app/pyproject.toml
COPY services/__init__.py /app/services/__init__.py
COPY services/installation_manager /app/services/installation_manager
RUN rm -rf /app/services/installation_manager/frontend

# Статика вне /app: в dev-режиме репозиторий монтируется поверх /app
# (./:/app в docker-compose.dev.yaml) и скрыл бы собранный фронтенд
COPY --from=frontend /frontend/dist /static

ENV PYTHONPATH=/app
ENV UPDATE_SERVICE_STATIC_DIR=/static

EXPOSE 8000

ENTRYPOINT ["python", "-m", "services.installation_manager"]
