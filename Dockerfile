FROM python:3.12-slim

ARG EXTRAS=""
ARG UID=1000
ARG GID=1000

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    git \
    ripgrep \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.20 /uv /uvx /usr/local/bin/

WORKDIR /app

# Install dependencies first for layer caching
COPY pyproject.toml uv.lock README.md ./
COPY packages/macchiato-remote/pyproject.toml packages/macchiato-remote/README.md ./packages/macchiato-remote/
COPY src ./src

RUN if [ -n "$EXTRAS" ]; then \
        uv sync --frozen --no-dev $(for e in $EXTRAS; do printf -- '--extra %s ' "$e"; done); \
    else \
        uv sync --frozen --no-dev; \
    fi

# Copy compatibility entrypoints (user config/secrets are mounted into /app/config at runtime)
COPY automation_daemon.py main.py feishu_ws_gateway.py mcp_server.py ./

RUN groupadd -g "${GID}" macchiato \
    && useradd -m -u "${UID}" -g "${GID}" -s /bin/bash macchiato \
    && mkdir -p /app/data /app/logs /app/config \
    && chown -R macchiato:macchiato /app

USER macchiato

EXPOSE 9380

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD macchiato doctor --daemon-only >/dev/null 2>&1 || exit 1

CMD ["macchiato-daemon"]
