FROM python:3.13-slim

# uv ставит зависимости строго по uv.lock — образ воспроизводим.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

# Зависимости — отдельным слоем: он пересобирается только при изменении lock-файла.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts
COPY data ./data

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000

# Миграции накатываются при каждом старте: контейнер всегда поднимается с актуальной схемой.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
