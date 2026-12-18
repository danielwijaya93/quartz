FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# Install runtime dependencies first for better layer caching.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-install-project --no-dev --no-cache

# Copy package source and install quartz (non-editable).
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable --no-cache

# Run as a dedicated non-root user with a writable workspace and config dir.
RUN useradd --create-home --shell /bin/bash quartz \
    && mkdir -p /workspace /home/quartz/.quartz \
    && chown -R quartz:quartz /workspace /home/quartz/.quartz

USER quartz
WORKDIR /workspace

EXPOSE 8765

ENTRYPOINT ["quartz"]
CMD ["serve", "--host", "0.0.0.0"]
