# syntax=docker/dockerfile:1.7

FROM dvt_dev_builder_image AS dev-builder
FROM dvt_base_odbc_image AS deps-builder

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libpq-dev unixodbc-dev \
 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock README.md /app/
COPY scripts/release/cli/pyproject.toml /app/scripts/release/cli/pyproject.toml
COPY contracts/pyproject.toml /app/contracts/pyproject.toml
COPY dvt_extension_api /app/dvt_extension_api

RUN --mount=type=bind,from=dev-builder,source=/usr/local/bin/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv,id=uv-cache-py3.13-bookworm \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    uv sync --locked --only-group task-benchmarking

FROM dvt_base_odbc_image AS memory-benchmark

RUN apt-get update \
 && apt-get install -y --no-install-recommends libpq5 git \
 && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH=/app:/app/contracts/src

COPY --from=deps-builder /opt/venv /opt/venv
COPY --from=dev-builder /build /build
COPY --from=dev-builder /app /app

COPY services/__init__.py /app/services/__init__.py
COPY services/task_benchmarking /app/services/task_benchmarking

WORKDIR /app

ENTRYPOINT ["python3", "-m", "services.task_benchmarking.main"]
