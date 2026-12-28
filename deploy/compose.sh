#!/usr/bin/env bash
# docker compose для боевого проекта с образом работающей версии. Примеры:
#   ./compose.sh ps
#   ./compose.sh logs --tail 100 api worker
#   ./compose.sh exec api python -m scripts.create_user you@example.com --role admin
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$(dirname "$0")/lib.sh"

prepare
use_current_version || die "рабочей версии ещё нет: сначала выполните deploy.sh"
[ ! -f "$STATE/operation" ] || log "ВНИМАНИЕ: есть незаконченная операция, её завершит ./deploy.sh" >&2
# Здесь нужен файл с последними правками, а не тот, с которым версия запускалась.
COMPOSE_YML="$MAIN_COMPOSE"
COMPOSE_PROGRESS=auto
trap - HUP PIPE
compose "$@"
