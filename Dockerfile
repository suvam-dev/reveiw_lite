FROM python:3.13-slim
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.11.27 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY reviewlite ./reviewlite
RUN uv sync --locked --no-dev \
    && useradd --create-home reviewlite \
    && mkdir -p /data \
    && chown reviewlite:reviewlite /data
USER reviewlite
ENV DATABASE_PATH=/data/reviewlite.db
EXPOSE 8000
CMD ["/app/.venv/bin/uvicorn", "reviewlite.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
