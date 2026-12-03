# syntax=docker/dockerfile:1
# Image for the Cloudflare container. Build context is the repository root
# (see wrangler.jsonc); the application layers match the root Dockerfile.
FROM ghcr.io/astral-sh/uv:0.9.8 AS uv
FROM litestream/litestream:0.5.18-scratch AS litestream

FROM python:3.12-slim AS builder
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY config ./config
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2
# One account per service: the app owns the data, the CV parser cannot read it,
# and the parser socket is shared only through the cvsocket group.
RUN groupadd --gid 1000 jobradar \
 && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin jobradar \
 && groupadd --gid 1002 cvsocket \
 && useradd --uid 1001 --gid 1002 --no-create-home --shell /usr/sbin/nologin cvparser
# Execute-only: the kernel then hides Litestream's environment (R2 credentials)
# from other processes of the same account.
COPY --from=litestream --chmod=0711 /usr/local/bin/litestream /usr/local/bin/litestream
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src
COPY --from=builder /app/config /app/config
COPY cloudflare/container/supervisor.py cloudflare/container/litestream.yml /app/cloudflare/
RUN chmod 0755 /app/cloudflare && chmod 0644 /app/cloudflare/*
EXPOSE 8805
# Starts as root only to hand each service its own account; see supervisor.py.
ENTRYPOINT ["/app/.venv/bin/python", "/app/cloudflare/supervisor.py"]
