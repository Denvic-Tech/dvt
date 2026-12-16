# syntax=docker/dockerfile:1.7

FROM dvt_dev_builder_image AS dev-builder
FROM dvt_base_image AS deps-builder

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libpq-dev \
 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock README.md /app/
COPY scripts/release/cli/pyproject.toml /app/scripts/release/cli/pyproject.toml
COPY contracts/pyproject.toml /app/contracts/pyproject.toml
COPY dvt_extension_api/pyproject.toml /app/dvt_extension_api/pyproject.toml

RUN --mount=type=bind,from=dev-builder,source=/usr/local/bin/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv,id=uv-cache-py3.13 \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    uv sync --locked --only-group project-scheduler

FROM dvt_base_image AS production

RUN apt-get update \
 && apt-get install -y --no-install-recommends libpq5 \
 && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH=/app:/app/contracts/src

COPY --from=deps-builder /opt/venv /opt/venv
COPY --from=dev-builder /build /build
COPY --from=dev-builder /app /app

EXPOSE ${PROJECT_SCHEDULER_PORT}

COPY services/__init__.py /app/services/__init__.py
COPY services/project_scheduler /app/services/project_scheduler

LABEL tech.denvic.task-admission="1"
ENV SERVICE_NAME=project_scheduler

# The shell only expands the variables and is replaced by uvicorn (exec),
# so uvicorn receives SIGTERM itself.
CMD ["sh", "-c", "exec python3 -m uvicorn --host \"${PROJECT_SCHEDULER_HOST}\" --port \"${PROJECT_SCHEDULER_PORT}\" services.project_scheduler.main:app"]
