#!/usr/bin/env bash
# Копия базы и изображений в backups/full/<время>/. Хранятся последние PLANNER_BACKUP_KEEP копий.
# Сервер при этом работает. Копии лежат на том же диске: от его поломки они не защищают.
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$(dirname "$0")/lib.sh"

prepare
lock 1800 || die "другая операция не закончилась за полчаса"
# Код 2 — не запускается только сам сервер: данные в порядке, и копия сейчас особенно нужна.
recover || [ $? -eq 2 ] || die "есть незаконченная операция, копировать нельзя"
use_current_version || die "рабочей версии ещё нет: сначала выполните deploy.sh"
# Сразу после включения сервера база ещё запускается.
start_storage || die "база не готова"
make_backup full media || die "копия не создана или не читается"
rotate_backups full "$(setting PLANNER_BACKUP_KEEP 14)"
log "копия готова: $BACKUP"
