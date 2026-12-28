#!/usr/bin/env bash
# Возвращает базу, а если они есть в копии, то и изображения:
#   ./restore.sh backups/full/20261227T030000Z
# Просит ввести имя копии. Перед заменой сохраняет текущее состояние в backups/before-restore/.
# На время восстановления api и worker остановлены.
#
# Данные готовятся рядом и подменяют прежние в конце; прежние удаляются, когда сервер уже работает с
# новыми. При сбое всё возвращается само. Если скрипт убили, порядок наведёт ближайший запуск
# deploy.sh по таймеру. Закрытый терминал восстановлению не мешает, ход пишется в state/restore.log.
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$(dirname "$0")/lib.sh"

[ $# -eq 1 ] || { echo "Использование: $0 <каталог копии>" >&2; exit 2; }
source_dir="$(cd "$1" 2>/dev/null && pwd -P)" || die "нет каталога $1"
[ -f "$source_dir/db.dump" ] || die "в $source_dir нет db.dump"
with_media=false
[ ! -f "$source_dir/media.tar.gz" ] || with_media=true

prepare
verify_copy "$source_dir"
lock 0 || die "уже идёт выгрузка, копирование или восстановление"
use_current_version || die "рабочей версии ещё нет: сначала выполните deploy.sh"

name="$(basename "$source_dir")"
echo "База$([ "$with_media" = false ] || echo ' и изображения') будут заменены копией $source_dir."
echo "Всё, что появилось после неё, исчезнет. Чтобы продолжить, введите имя копии: $name"
read -r answer || true
[ "${answer:-}" = "$name" ] || die "не подтверждено, ничего не изменено"

exec 3>&1 >"$STATE/restore.log" 2>&1
TERMINAL=3

# Незаконченную выгрузку завершать не нужно: восстанавливать могут как раз потому, что сервер не
# запускается. А данные прошлого восстановления сначала приводятся в порядок.
wait_tasks || die "дождитесь её окончания"
start_storage || die "база или Redis не запустились"
case "$(read_state operation)" in
  restore) rollback_data || die "не удалось отменить прошлое восстановление: $STATE/restore.log" ;;
  restore-finish) drop_old_data || die "не удалось закончить прошлое восстановление: $STATE/restore.log" ;;
esac
databases="$(list_databases)" || die "база не отвечает на запросы"
! grep -qx planner_before <<<"$databases" || die "есть база planner_before неизвестного происхождения, проверьте её"

check_dump "$source_dir/db.dump" || die "копия базы не читается"
[ "$with_media" = false ] || tar -tzf "$source_dir/media.tar.gz" >/dev/null ||
  die "копия изображений не читается"

finish() {
  local code=$?
  trap - EXIT
  trap '' INT TERM
  if [ "$(read_state operation)" = restore ]; then
    log "восстановление не удалось, возвращаю прежнее состояние"
    recover || log "ВНИМАНИЕ: прежнее состояние не возвращено, следующий запуск deploy.sh попробует снова"
    [ "$code" -ne 0 ] || code=1
  fi
  [ "$code" -eq 0 ] || log "подробности: $STATE/restore.log"
  exit "$code"
}
trap finish EXIT
trap 'exit 130' INT TERM

write_state operation restore
log "останавливаю сервер"
compose stop api worker
make_backup before-restore media || die "не удалось сохранить текущее состояние"
log "текущее состояние сохранено: $BACKUP"

log "восстанавливаю базу"
sql "DROP DATABASE IF EXISTS planner_restore WITH (FORCE)"
sql "CREATE DATABASE planner_restore OWNER planner TEMPLATE template0"
compose exec -T db pg_restore -U planner -d planner_restore --no-owner --exit-on-error \
  <"$source_dir/db.dump"
if [ "$with_media" = true ]; then
  log "распаковываю изображения"
  in_media 'rm -rf .restore; mkdir .restore; tar -C .restore -xzf -' <"$source_dir/media.tar.gz"
fi

switch_databases planner_restore planner_before || die "не удалось подменить базу"
# Копия могла быть сделана прежней версией сервера.
log "миграции"
compose run --rm --no-deps -T migrate </dev/null || die "миграции не выполнены"
[ "$with_media" = false ] || in_media "$MEDIA_SWITCH" </dev/null

# Дальше возврата нет: новые данные на месте, проверены и записаны на диск.
write_state operation restore-finish
log "запускаю сервер"
recover || die "данные восстановлены, но сервер не запустился: ./compose.sh logs api worker"
rotate_backups before-restore "$(setting PLANNER_RESTORE_BACKUP_KEEP 3)" "$source_dir"
log "готово: восстановлено из $source_dir"
