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
    uv sync --locked --only-group task-worker

FROM dvt_base_odbc_image AS production

RUN apt-get update \
 && apt-get install -y --no-install-recommends libpq5 \
 && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH=/app:/app/contracts/src

RUN groupadd --gid 10001 dvt && useradd --uid 10001 --gid dvt --create-home dvt \
 && install -d -o dvt -g dvt /app/data /app/logs /app/tmp /app/extensions /app/installation

# The worker installs approved dependencies into its own virtual environment.
COPY --from=deps-builder --chown=dvt:dvt /opt/venv /opt/venv
COPY --from=dev-builder /build /build
COPY --from=dev-builder /app /app

COPY services/__init__.py /app/services/__init__.py
COPY services/task_worker /app/services/task_worker

LABEL tech.denvic.task-admission="1"
COPY locales /app/locales
ENV SERVICE_NAME=task-worker HOME=/home/dvt
USER dvt

# Exec form: the service process must receive SIGTERM itself (no shell in between).
CMD ["python3", "-m", "services.task_worker.main"]
