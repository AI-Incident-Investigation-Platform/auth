FROM python:3.14.8-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=kit /pyproject.toml /aiip-kit/
COPY --from=kit /aiip_kit /aiip-kit/aiip_kit
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev --no-editable

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable


FROM python:3.14.8-slim

RUN useradd --create-home --shell /bin/bash app
WORKDIR /app

COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --from=builder --chown=app:app /app/src /app/src
COPY --chown=app:app alembic.ini ./alembic.ini
COPY --chown=app:app alembic ./alembic
COPY --chown=app:app service_clients.toml ./service_clients.toml

USER app

ENV PATH="/app/.venv/bin:$PATH" \
    MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=131072

ARG SERVICE_VERSION=dev
ENV SERVICE__VERSION=$SERVICE_VERSION

CMD ["python", "-m", "src"]
