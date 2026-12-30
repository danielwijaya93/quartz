FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.15 /uv /uvx /usr/local/bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# Install runtime dependencies first for better layer caching.
COPY pyproject.toml uv.lock README.md LICENSE SECURITY.md ./
RUN uv sync --frozen --no-install-project --no-dev --no-cache

# Copy package source and bundled docs, then install quartz-agent (non-editable).
COPY src ./src
COPY docs ./docs
RUN uv sync --frozen --no-dev --no-editable --no-cache

# Run as a dedicated non-root user with a writable workspace and config dir.
RUN useradd --create-home --shell /bin/bash quartz \
    && mkdir -p /workspace /home/quartz/.quartz \
    && chown -R quartz:quartz /workspace /home/quartz/.quartz

USER quartz
WORKDIR /workspace

ENTRYPOINT ["quartz"]
CMD ["--help"]
