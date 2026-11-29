# Официальный образ postgis/postgis собран только под amd64, поэтому ставим PostGIS
# поверх postgres из репозитория PGDG — там есть пакеты и для arm64 (Apple Silicon).
FROM postgres:17-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-17-postgis-3 \
    && rm -rf /var/lib/apt/lists/*

COPY init.sql /docker-entrypoint-initdb.d/10-init.sql
