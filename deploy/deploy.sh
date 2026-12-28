#!/usr/bin/env bash
# Ставит свежий образ api из ветки main. Запускается по таймеру; права root не нужны, достаточно
# группы docker. Меняется только образ: compose.prod.yml, скрипты и образ базы обновляет человек.
#
#   ./deploy.sh           поставить новую версию, если она есть
#   ./deploy.sh --force   то же, даже если версия уже стоит (применить изменённые .env и
#                         compose.prod.yml) или раньше не заработала
#
# Каждый запуск сначала заканчивает то, что не закончил прерванный: выгрузку или восстановление.
# Сбой миграции — прежняя версия продолжает работать. Сбой запуска — возвращается прежняя версия.
# Схема базы при этом остаётся новой, поэтому миграции должны быть совместимы с прежним кодом.
# База из копии сама не восстанавливается: для этого есть restore.sh.
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$(dirname "$0")/lib.sh"

FORCE=false
case "${1:-}" in
  "") ;;
  --force) FORCE=true ;;
  *) echo "Использование: $0 [--force]" >&2; exit 2 ;;
esac

prepare
lock 0 || { log "уже идёт выгрузка, копирование или восстановление; выхожу"; exit 0; }
running=true
recover || {
  [ $? -eq 2 ] || die "порядок не наведён, следующий запуск попробует снова"
  running=false
  log "рабочая версия не запускается, ищу новую"
}

repository="$(setting PLANNER_API_REPOSITORY ghcr.io/kevlon-pixel/adventure-assistant-server-api)"
current="$(read_state current)"
API_IMAGE="${current:-none}"
pin_images

# Отказ реестра — не вина версии: неудачной она не считается, следующий запуск попробует снова.
if ! output="$(docker pull -q "$repository:main" 2>&1)"; then
  if grep -qiE 'denied|unauthorized|forbidden' <<<"$output"; then
    die "реестр отказал в доступе к $repository: откройте пакет на GitHub или выполните docker login ghcr.io"
  fi
  die "не удалось скачать $repository:main: $output"
fi
digests="$(docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$repository:main")"
candidate="$(grep -m 1 "^$repository@sha256:" <<<"$digests")" ||
  die "не удалось определить digest образа $repository:main"

if [ "$FORCE" = false ]; then
  if [ "$candidate" = "$current" ]; then
    [ "$running" = true ] || die "новой версии нет, а рабочая не запускается, нужен человек"
    log "новой версии нет"
    exit 0
  fi
  if grep -qxF "$candidate" "$STATE/failed" 2>/dev/null; then
    log "версия $candidate уже не заработала, жду следующую (повторить: deploy.sh --force)"
    [ "$running" = true ] || die "рабочая версия не запускается, нужен человек"
    exit 0
  fi
fi

# Своя ссылка по digest: без неё образ теряет имя, как только тег main уйдёт к следующей версии, и
# уборка в конце его не найдёт. Слои уже скачаны, поэтому это быстро.
docker pull -q "$candidate" >/dev/null || die "не удалось закрепить образ $candidate"

expected="$(sed -n 's/^x-planner-deploy-contract: *//p' "$MAIN_COMPOSE")"
actual="$(docker image inspect -f '{{index .Config.Labels "planner.deploy.contract"}}' "$candidate")"
if [ -z "$expected" ] || [ "$actual" != "$expected" ]; then
  die "контракт выгрузки не совпал: у образа «$actual», у файлов на сервере «$expected»." \
    "Обновите файлы из deploy/ той же версии. Прежняя версия работает, база не тронута"
fi
[[ "$(setting PLANNER_DB_IMAGE '')" == *@sha256:* ]] || die "PLANNER_DB_IMAGE должен содержать digest (@sha256:…)"

API_IMAGE="$candidate"
COMPOSE_YML="$MAIN_COMPOSE"
log "новая версия: $candidate"
log "сейчас стоит: ${current:-ничего}"
start_storage || die "база или Redis не запустились"
pin_images

# Сорвавшийся запрос — не пустая база: без копии обновлять нельзя.
schema="$(sql "SELECT to_regclass('public.alembic_version')" planner)" || die "база не отвечает на запросы"
if [ -n "$schema" ]; then
  make_backup deploy || die "копия базы не создана или не читается, обновление отменено"
  rotate_backups deploy "$(setting PLANNER_DEPLOY_BACKUP_KEEP 5)"
  log "копия базы: $BACKUP"
else
  log "база пустая, копия не нужна"
fi

mark_failed() {
  { read_state failed | grep -vxF "$candidate" || true; printf '%s\n' "$candidate"; } | save_state failed ||
    log "ВНИМАНИЕ: не удалось запомнить неудачную версию"
}

# Незаконченное восстановление остаётся записанным: оно включает всё, что нужно и после выгрузки.
[ "$(read_state operation)" = restore-finish ] || write_state operation deploy

log "миграции"
if ! compose run --rm --no-deps -T migrate </dev/null >"$FAILURE_LOG" 2>&1; then
  mark_failed
  [ "$running" = false ] || clear_operation
  die "миграции не выполнены, новая версия не запускалась. Подробности: $FAILURE_LOG"
fi

log "запуск"
if ! start_app; then
  mark_failed
  compose logs --no-color --tail 200 api worker >"$FAILURE_LOG" 2>&1 || true
  log "версия не заработала"
  recover || die "прежняя версия тоже не запустилась, следующий запуск попробует снова. Подробности: $FAILURE_LOG"
  [ -n "$current" ] || die "версия остановлена, прежней нет. Подробности: $FAILURE_LOG"
  die "прежняя версия возвращена. Подробности: $FAILURE_LOG"
fi

# Файл — раньше, чем current: рабочей версия становится одной последней записью.
save_state "$(version_compose "$candidate")" <"$MAIN_COMPOSE"
[ "$candidate" = "$current" ] || [ -z "$current" ] || write_state previous "$current"
write_state current "$candidate"
[ "$(read_state operation)" = restore-finish ] || clear_operation
pin_images

rm -f "$FAILURE_LOG"
[ ! -f "$STATE/failed" ] || { grep -vxF "$candidate" "$STATE/failed" || true; } | save_state failed

if [ -f "$ROOT/secrets/firebase-service-account.json" ] &&
  ! compose exec -T worker test -r /run/secrets/planner/firebase-service-account.json </dev/null; then
  log "ВНИМАНИЕ: сервер не может прочитать ключ Firebase, напоминаний не будет (нужны права 640, каталогу 750)"
fi

# Остаются только текущая и прошлая версии, иначе диск постепенно заполнится.
previous="$(read_state previous)"
docker image ls --digests --format '{{.Repository}}@{{.Digest}}' "$repository" | sort -u |
  while read -r image; do
    [ "$image" = "$candidate" ] || [ "$image" = "$previous" ] || docker image rm "$image" >/dev/null 2>&1 || true
  done
for file in "$STATE"/compose/*.yml; do
  [ "$file" = "$STATE/$(version_compose "$candidate")" ] ||
    [ "$file" = "$STATE/$(version_compose "${previous:-none}")" ] || rm -f "$file"
done

log "готово: работает $candidate"
