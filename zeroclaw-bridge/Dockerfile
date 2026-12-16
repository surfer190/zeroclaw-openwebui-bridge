# Multi-stage build: uv resolves and installs the locked runtime environment,
# then only the virtualenv and app are copied into a minimal Python Alpine image.
FROM ghcr.io/astral-sh/uv:python3.12-alpine AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app.py ./

FROM python:3.12-alpine AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN addgroup -S bridge && adduser -S -G bridge -u 10001 bridge

COPY --from=builder --chown=bridge:bridge /app/.venv /app/.venv
COPY --from=builder --chown=bridge:bridge /app/app.py /app/app.py

USER 10001
EXPOSE 8000

# app.py defaults BRIDGE_HOST=127.0.0.1. For host networking keep that default.
# To publish a container port instead, set BRIDGE_HOST=0.0.0.0 and map the port
# only on host loopback (-p 127.0.0.1:8000:8000).
CMD ["python", "app.py"]
