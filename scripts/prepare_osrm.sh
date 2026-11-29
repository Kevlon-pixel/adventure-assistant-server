#!/usr/bin/env bash
# Готовит данные для маршрутизатора OSRM: скачивает выгрузку OpenStreetMap по региону
# и строит по ней графы дорог для пешего и автомобильного профилей.
# Запускать один раз (и повторно — чтобы обновить карту). Занимает несколько минут.
set -euo pipefail

REGION_URL="${REGION_URL:-https://download.geofabrik.de/russia/kaliningrad-latest.osm.pbf}"
IMAGE="ghcr.io/project-osrm/osrm-backend:v5.27.1"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DATA="$ROOT/osrm-data"

mkdir -p "$DATA"
if [ ! -f "$DATA/region.osm.pbf" ]; then
  echo "Скачивание $REGION_URL"
  curl -L --fail -o "$DATA/region.osm.pbf.part" "$REGION_URL"
  mv "$DATA/region.osm.pbf.part" "$DATA/region.osm.pbf"
fi

for profile in foot car; do
  echo "Построение графа: $profile"
  mkdir -p "$DATA/$profile"
  # У каждого профиля свой каталог: файлы графа называются одинаково.
  ln -f "$DATA/region.osm.pbf" "$DATA/$profile/region.osm.pbf"
  docker run --rm -v "$DATA/$profile:/data" "$IMAGE" osrm-extract -p "/opt/$profile.lua" /data/region.osm.pbf
  docker run --rm -v "$DATA/$profile:/data" "$IMAGE" osrm-partition /data/region.osrm
  docker run --rm -v "$DATA/$profile:/data" "$IMAGE" osrm-customize /data/region.osrm
  rm -f "$DATA/$profile/region.osm.pbf"
done

echo "Готово. Запуск: docker compose --profile routing up -d"
