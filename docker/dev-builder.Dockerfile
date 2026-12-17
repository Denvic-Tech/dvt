# syntax=docker/dockerfile:1.7

FROM dvt_base_image AS proto

COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md /app/
COPY scripts/release/cli/pyproject.toml /app/scripts/release/cli/pyproject.toml
COPY contracts /app/contracts
COPY dvt_extension_api/pyproject.toml /app/dvt_extension_api/pyproject.toml

ENV UV_PROJECT_ENVIRONMENT=/opt/proto-venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH="/opt/proto-venv/bin:${PATH}"

RUN --mount=type=cache,target=/root/.cache/uv,id=uv-cache-py3.13 \
    uv sync --locked --only-group proto
RUN python -m contracts.tools.gen_protos

FROM dvt_base_image AS builder

COPY --from=proto /usr/local/bin/uv /usr/local/bin/uv
COPY --from=proto /app/contracts /app/contracts
RUN mkdir -p /build

COPY core /app/core
COPY src /app/src
COPY dvt_extension_api /app/dvt_extension_api
COPY config.py RELEASE pyproject.toml logging.yaml /app/
