#!/usr/bin/env bash
# Готовит данные для маршрутизатора OSRM: скачивает выгрузку OpenStreetMap по региону
# и строит по ней графы дорог для пешего и автомобильного профилей. Занимает несколько минут.
# Уже скачанная карта используется повторно; свежую скачивает запуск с --update.
set -euo pipefail

UPDATE=false
case "${1:-}" in
  "") ;;
  --update) UPDATE=true ;;
  *) echo "Использование: $0 [--update]" >&2; exit 2 ;;
esac

REGION_URL="${REGION_URL:-https://download.geofabrik.de/russia/kaliningrad-latest.osm.pbf}"
IMAGE="ghcr.io/project-osrm/osrm-backend:v5.27.1"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DATA="$ROOT/osrm-data"
PBF="$DATA/region.osm.pbf"
PROFILES="foot car"
# Работающий OSRM читает файлы графа с диска, и переписывать их под ним нельзя: он отвечает
# мусором. Поэтому новые графы строятся в стороне и подменяют прежние, когда готовы оба.
BUILD="$DATA/build"
PREVIOUS="$DATA/previous"
# Время сборки графов. OSRM повторяет его в каждом ответе: по нему сервер узнаёт маршруты,
# построенные по другим графам.
VERSION="$(date -u +%Y%m%dT%H%M%SZ)"

# Если подмену прервали на середине, прежний граф возвращается на место. SIGKILL перехватить
# нельзя: после него граф вернёт следующий запуск.
restore() {
  rm -f "$PBF.part"
  for profile in $PROFILES; do
    if [ ! -d "$DATA/$profile" ] && [ -d "$PREVIOUS/$profile" ]; then
      mv "$PREVIOUS/$profile" "$DATA/$profile"
    fi
  done
}
trap restore EXIT

# Обрыв соединения curl замечает, только если сервер заранее назвал размер файла. Поэтому конец
# карты проверяется отдельно: по контрольной сумме, если она есть, иначе по самому файлу — он
# состоит из блоков с указанной длиной, и последний обязан закончиться вместе с файлом.
check_map() {
  uv run --no-project --quiet python - "$1" "$2" <<'PY'
import hashlib
import os
import sys

path, checksum = sys.argv[1:]


def varint(data, pos):
    value = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return value, pos


# Поле datasize (номер 3) из BlobHeader.
def blob_size(header):
    pos, size = 0, None
    while pos < len(header):
        key, pos = varint(header, pos)
        value, pos = varint(header, pos)
        if key == 3 << 3:
            size = value
        elif key & 7 == 2:
            pos += value
    return size


def is_whole(file, total):
    pos = 0
    while pos < total:
        file.seek(pos)
        length = int.from_bytes(file.read(4), "big")
        # Больше 64 КиБ заголовок блока быть не может.
        if not 0 < length <= 65536:
            return False
        try:
            size = blob_size(file.read(length))
        except IndexError:
            return False
        if size is None:
            return False
        pos += 4 + length + size
    return pos == total


with open(path, "rb") as file:
    if checksum:
        digest = hashlib.md5()
        for part in iter(lambda: file.read(1 << 20), b""):
            digest.update(part)
        ok = digest.hexdigest() == checksum.lower()
    else:
        ok = is_whole(file, os.path.getsize(path))
if not ok:
    sys.exit("Карта скачана не целиком, прежние данные не изменены. Повторите запуск")
PY
}

mkdir -p "$DATA"
restore
if [ "$UPDATE" = true ] || [ ! -f "$PBF" ]; then
  echo "Скачивание $REGION_URL"
  # -R сохраняет дату выгрузки. Прежний файл заменяется, только когда новый скачан целиком.
  # Geofabrik перенаправляет на выгрузку с датой в имени: сумма берётся от неё же, иначе между
  # двумя запросами могла бы выйти новая карта.
  MAP_URL="$(curl -L --fail -R -o "$PBF.part" -w '%{url_effective}' "$REGION_URL")"
  # Вместо карты сервер или сеть могут отдать страницу с кодом 200.
  if ! head -c 64 "$PBF.part" | LC_ALL=C grep -aq OSMHeader; then
    echo "Скачанный файл — не карта OpenStreetMap, прежние данные не изменены" >&2
    exit 1
  fi
  CHECKSUM="$(curl -sL --fail --max-time 60 "$MAP_URL.md5" | head -c 32 | tr -d '\0' || true)"
  if [[ ! "$CHECKSUM" =~ ^[0-9a-fA-F]{32}$ ]]; then
    echo "Контрольной суммы рядом с картой нет, проверяется сам файл"
    CHECKSUM=""
  fi
  check_map "$PBF.part" "$CHECKSUM"
  mv "$PBF.part" "$PBF"
else
  echo "Карта уже скачана, новая не загружается. Свежую скачивает make osrm-update"
fi
MAP_DATE="$(date -r "$PBF" +%d.%m.%Y)"

rm -rf "$BUILD"
for profile in $PROFILES; do
  echo "Построение графа: $profile"
  mkdir -p "$BUILD/$profile"
  # У каждого профиля свой каталог: файлы графа называются одинаково.
  ln -f "$PBF" "$BUILD/$profile/region.osm.pbf"
  docker run --rm -v "$BUILD/$profile:/data" "$IMAGE" \
    osrm-extract -d "$VERSION" -p "/opt/$profile.lua" /data/region.osm.pbf
  docker run --rm -v "$BUILD/$profile:/data" "$IMAGE" osrm-partition /data/region.osrm
  docker run --rm -v "$BUILD/$profile:/data" "$IMAGE" osrm-customize /data/region.osrm
  rm -f "$BUILD/$profile/region.osm.pbf"
done

# Прежние графы остаются до перезапуска OSRM: он ещё держит их открытыми.
rm -rf "$PREVIOUS"
mkdir "$PREVIOUS"
for profile in $PROFILES; do
  if [ -d "$DATA/$profile" ]; then
    mv "$DATA/$profile" "$PREVIOUS/$profile"
  fi
  mv "$BUILD/$profile" "$DATA/$profile"
done
rm -rf "$BUILD"

# Перезапускаются только работающие OSRM, которым подключён именно этот каталог. Фильтр
# `docker ps --filter volume` не годится: Docker Desktop сравнивает в нём свои внутренние пути.
running=""
for id in $(docker ps -q --filter "ancestor=$IMAGE"); do
  if docker inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' "$id" | grep -qxF "$DATA"; then
    running="$running $id"
  fi
done
if [ -n "$running" ]; then
  echo "Перезапуск OSRM на новых графах"
  # shellcheck disable=SC2086 — идентификаторы разделены пробелами намеренно.
  docker restart $running >/dev/null
  echo "Готово: графы построены по файлу карты от $MAP_DATE, сохранённые маршруты обновятся сами."
else
  echo "Готово: графы построены по файлу карты от $MAP_DATE. Запуск: docker compose --profile routing up -d"
fi
rm -rf "$PREVIOUS"
