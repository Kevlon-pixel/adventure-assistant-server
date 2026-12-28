FROM python:3.13-slim

# uv ставит зависимости строго по uv.lock — образ воспроизводим.
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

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

# В боевом режиме сервер работает не от root (см. deploy/compose.prod.yml), а новый том media
# получает владельца от этого каталога. Во второй скрипт загрузки городов скачивает справочник.
# USER здесь не задан: в локальных томах уже лежат файлы root.
RUN install -d -o 10001 -g 10001 /data/media /app/geonames-data

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000

# Миграции накатываются при каждом старте: контейнер всегда поднимается с актуальной схемой.
# В боевом режиме команда другая: миграции там — отдельный шаг выгрузки.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
