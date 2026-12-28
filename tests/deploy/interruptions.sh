#!/usr/bin/env bash
# Что останется от сервера, если выгрузку или восстановление оборвать на середине. Скрипты из deploy/
# работают с настоящими контейнерами, а kill -9 приходится на точно выбранную команду docker: её
# подменяет обёртка. После обрыва, как и на сервере, запускается deploy.sh.
#
# Нужны Linux, Docker, реестр и собранные образы. Запуск — см. задание build в .github/workflows/ci.yml:
#   REGISTRY=localhost:5000 API_IMAGE=localhost:5000/api:main DB_IMAGE=localhost:5000/db@sha256:… \
#     tests/deploy/interruptions.sh [имя теста]…
set -euo pipefail

: "${REGISTRY:?}" "${API_IMAGE:?}" "${DB_IMAGE:?}"
SOURCES="${DEPLOY_DIR:-$(cd "$(dirname "$0")/../../deploy" && pwd)}"
WORK="$(mktemp -d)"
SERVER="$WORK/server"
REPOSITORY="$REGISTRY/interruptions-api"
# Отдельное имя: старые образы самого REPOSITORY удаляет deploy.sh.
BUILDS=planner-interruptions-build
# Имя не planner: рядом может работать настоящий проект.
export COMPOSE_PROJECT_NAME=planner-interruptions
PORT=18011
REAL_DOCKER="$(command -v docker)"
export REAL_DOCKER

project_filter=(--filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")

clean() {
  docker ps -aq "${project_filter[@]}" | xargs -r docker rm -f >/dev/null
  docker volume ls -q "${project_filter[@]}" | xargs -r docker volume rm >/dev/null
  docker network ls -q "${project_filter[@]}" | xargs -r docker network rm >/dev/null
}
trap 'clean; rm -rf "$WORK"' EXIT

# --- Обёртки, которые обрывают скрипт: он запущен в своей группе процессов, и kill 0 убивает её всю ---

mkdir -p "$WORK/bin"
cat >"$WORK/bin/docker" <<'SH'
#!/usr/bin/env bash
if [ -n "${CRASH_AT:-}" ] && [[ "${PLANNER_API_IMAGE:-} $*" == $CRASH_AT ]]; then
  touch "$CRASH_MARK"
  case "$CRASH_HOW" in
    before) kill -KILL 0 ;;
    after) "$REAL_DOCKER" "$@"; kill -KILL 0 ;;
    during) "$REAL_DOCKER" "$@" & sleep 6; kill -KILL 0 ;;
    refuse) exit 1 ;;
    pretend) "$REAL_DOCKER" "$@"; exit 0 ;;
  esac
fi
exec "$REAL_DOCKER" "$@"
SH
# Обрыв посреди записи файла версии: cp успел создать пустой файл, mv не успел ничего.
cat >"$WORK/bin/cp" <<'SH'
#!/usr/bin/env bash
if [ -n "${CRASH_FILES:-}" ]; then : >"${@: -1}"; touch "$CRASH_MARK"; kill -KILL 0; fi
exec /usr/bin/cp "$@"
SH
cat >"$WORK/bin/mv" <<'SH'
#!/usr/bin/env bash
if [ -n "${CRASH_FILES:-}" ] && [[ "${@: -1}" == */compose/* ]]; then touch "$CRASH_MARK"; kill -KILL 0; fi
exec /usr/bin/mv "$@"
SH
chmod +x "$WORK"/bin/*
export CRASH_MARK="$WORK/crashed"

# script <имя> [аргументы]: обычный запуск; код возврата в CODE.
script() {
  CODE=0
  (cd "$SERVER" && PATH="$WORK/bin:$PATH" setsid -w "./$1" "${@:2}") >>"$WORK/log" 2>&1 || CODE=$?
}

# crash <before|after|during|refuse|pretend> <образец команды> <скрипт> [аргументы]
crash() {
  rm -f "$CRASH_MARK"
  CRASH_HOW="$1" CRASH_AT="$2" script "${@:3}"
  [ -f "$CRASH_MARK" ] || fail "скрипт не дошёл до места обрыва: $2"
}

restore() { script restore.sh "$1" <<<"$(basename "$1")"; }
crash_restore() { crash "$1" "$2" restore.sh "$3" <<<"$(basename "$3")"; }

# --- Версии сервера ---

# build <имя> <строки Dockerfile>
build() { printf 'FROM %s\n%s\n' "$API_IMAGE" "$2" | docker build -q -t "$BUILDS:$1" - >/dev/null; }

# Делает версию свежей в реестре. Её digest — в DIGEST.
publish() {
  docker tag "$BUILDS:$1" "$REPOSITORY:main"
  docker push -q "$REPOSITORY:main" >/dev/null
  DIGEST="$(docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$REPOSITORY:main" |
    grep "^$REPOSITORY@")"
}

migration() {
  local head
  head="$(docker run --rm "$API_IMAGE" alembic heads 2>/dev/null | cut -d ' ' -f 1)"
  printf 'from alembic import op\\nrevision="test"\\ndown_revision="%s"\\nbranch_labels=None\\n' "$head"
  printf 'depends_on=None\\ndef upgrade():\\n    op.execute("%s")\\n' "$1"
}

# --- Проверки ---

fail() { echo "    $*"; exit 1; }
api() { docker inspect -f "$1" "$COMPOSE_PROJECT_NAME-$2-1" 2>/dev/null; }
query() { docker exec "$COMPOSE_PROJECT_NAME-db-1" psql -U planner -d planner -qAtc "$1"; }
in_api() { docker exec "$COMPOSE_PROJECT_NAME-api-1" sh -c "$1"; }

set_data() {
  query "CREATE TABLE IF NOT EXISTS probe (value text); DELETE FROM probe; INSERT INTO probe VALUES ('$1')"
  in_api "rm -rf /data/media/*; mkdir /data/media/$1; echo $1 > /data/media/$1/a.jpg"
}
data() { printf '%s/%s' "$(query 'SELECT value FROM probe')" "$(in_api 'cd /data/media; ls -A | tr "\n" " "')"; }

# expect <digest> [данные]: сервер отвечает, обе службы на этой версии, лишних баз и каталогов нет.
expect() {
  local service
  curl -fsS -m 5 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 || fail "сервер не отвечает"
  for service in api worker; do
    [ "$(api '{{.State.Status}} {{.Config.Image}}' $service)" = "running $1" ] || fail "$service не на той версии"
  done
  [ -z "$(query "SELECT datname FROM pg_database WHERE datname LIKE 'planner\_%' AND datname <> 'planner_test'")" ] ||
    fail "остались лишние базы"
  [ -z "${2:-}" ] || [ "$(data)" = "$2/$2 " ] || fail "данные: $(data), ожидались $2"
}

# Чистый сервер с версией first и данными «new». С аргументом backup есть и копия с данными «old».
start() {
  clean
  rm -rf "$SERVER"
  /usr/bin/cp -R "$SOURCES" "$SERVER"
  {
    echo "PLANNER_API_REPOSITORY=$REPOSITORY"
    echo "PLANNER_DB_IMAGE=$DB_IMAGE"
    echo "PLANNER_DB_PASSWORD=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    echo "APP_JWT_SECRET=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
    echo "PLANNER_GID=$(id -g)"
    echo "PLANNER_PORT=$PORT"
    echo "PLANNER_SUBNET=172.31.78.0/24"
    echo "PLANNER_GATEWAY=172.31.78.1"
    echo "FORWARDED_ALLOW_IPS=172.31.78.1"
    echo "PLANNER_HEALTH_TIMEOUT_S=40"
  } >"$SERVER/.env"
  chmod 600 "$SERVER/.env"
  publish first
  FIRST="$DIGEST"
  script deploy.sh
  expect "$FIRST"
  if [ "${1:-}" = backup ]; then
    set_data old
    script backup.sh
    COPY="$(echo "$SERVER"/backups/full/2*)"
    [ -f "$COPY/db.dump" ] || fail "копия не создана"
  fi
  set_data new
}

# --- Тесты ---

# Версия не заработала, и скрипт убит, пока возвращал прежнюю.
test_deploy_killed_during_rollback() {
  start
  publish broken
  crash before "*$FIRST* up * api" deploy.sh
  script deploy.sh
  expect "$FIRST" new
}

# Скрипт убит, а контейнер с миграцией работает дальше: второй рядом появиться не должно.
test_deploy_killed_during_migration() {
  start
  publish slow
  crash during "* run *migrate" deploy.sh
  local running most=0 attempt
  for attempt in 1 2 3; do
    script deploy.sh &
    while [ -n "$(jobs -rp)" ]; do
      running="$(docker ps -q "${project_filter[@]}" --filter label=com.docker.compose.service=migrate | wc -l)"
      [ "$running" -le "$most" ] || most="$running"
      sleep 0.3
    done
    [ "$(cat "$SERVER/state/current")" != "$DIGEST" ] || break
  done
  [ "$most" -eq 1 ] || fail "миграций одновременно: $most (попыток: $attempt)"
  expect "$DIGEST" new
}

# Прежняя версия не работает с новой схемой, поэтому вернуть её нельзя. Копия и следующая версия при
# этом должны проходить, а неудачная — только с --force.
test_previous_version_does_not_start() {
  start
  publish broken
  export CRASH_HOW=refuse CRASH_AT="*$FIRST* up * api"
  script deploy.sh
  [ "$CODE" -ne 0 ] || fail "сбой возврата не отмечен"
  script backup.sh
  if [ "$CODE" -ne 0 ] || [ ! -f "$(echo "$SERVER"/backups/full/2*)/db.dump" ]; then fail "копия не сделана"; fi
  publish second
  /usr/bin/cp "$SERVER/state/failed" "$WORK/failed"
  echo "$DIGEST" >>"$SERVER/state/failed"
  script deploy.sh
  [ "$CODE" -ne 0 ] || fail "сервер не работает, а код возврата 0"
  if [ "${WITH_FORCE:-}" = yes ]; then
    script deploy.sh --force
  else
    /usr/bin/cp "$WORK/failed" "$SERVER/state/failed"
    script deploy.sh
  fi
  expect "$DIGEST"
  [ "$(query 'SELECT value FROM probe')" = new ] || fail "данные потеряны"
  [ ! -f "$SERVER/state/operation" ] || fail "операция осталась незаконченной"
}

test_previous_version_does_not_start_force() { WITH_FORCE=yes test_previous_version_does_not_start; }

# Настройки читаются так же, как их читает Compose, а негодные отклоняются до любых изменений.
test_settings_are_read_like_compose() {
  start
  echo 'PLANNER_DEPLOY_BACKUP_KEEP="1" # одной хватит' >>"$SERVER/.env"
  sed -i 's/^PLANNER_HEALTH_TIMEOUT_S=.*/PLANNER_HEALTH_TIMEOUT_S=40 # секунд/' "$SERVER/.env"
  script deploy.sh --force
  publish second
  script deploy.sh
  expect "$DIGEST" new
  [ "$(find "$SERVER/backups/deploy" -name db.dump | wc -l)" -eq 1 ] || fail "лишние копии не удалены"
  echo 'PLANNER_BACKUP_KEEP=много' >>"$SERVER/.env"
  publish first
  script deploy.sh
  [ "$CODE" -ne 0 ] || fail "негодное число принято"
  expect "$(cat "$SERVER/state/current")" new
}

# Часы раньше спешили: копии «из будущего» не должны вытеснить только что сделанную.
test_fresh_copy_survives_clock_change() {
  start
  mkdir -p "$SERVER"/backups/deploy/2099010{1..6}T000000Z
  publish second
  script deploy.sh
  expect "$DIGEST" new
  [ -n "$(find "$SERVER/backups/deploy" -name db.dump)" ] || fail "свежая копия удалена"
}

# Оборвана запись файла compose заработавшей версии, а следующая версия оказалась неисправной.
test_compose_copy_interrupted() {
  start
  publish second
  rm -f "$CRASH_MARK"
  CRASH_FILES=1 script deploy.sh
  [ -f "$CRASH_MARK" ] || fail "обрыва не было"
  publish broken
  script deploy.sh
  expect "$(cat "$SERVER/state/current")" new
}

# Сервер остановлен, данные ещё прежние.
test_restore_killed_after_stop() {
  start backup
  crash_restore after "* stop api worker" "$COPY"
  script deploy.sh
  expect "$FIRST" new
}

test_restore_killed_after_rename() {
  start backup
  crash_restore after "*RENAME TO planner_before*" "$COPY"
  script deploy.sh
  expect "$FIRST" new
}

# То же, но вместо deploy.sh человек повторил восстановление.
test_restore_repeated_after_kill() {
  start backup
  crash_restore after "*RENAME TO planner_before*" "$COPY"
  restore "$COPY"
  expect "$FIRST" old
}

# Новые данные на месте, сервер ещё не запущен.
test_restore_killed_before_start() {
  start backup
  crash_restore before "* up * api" "$COPY"
  script deploy.sh
  expect "$FIRST" old
}

# База отказала во втором переименовании.
test_restore_rename_refused() {
  start backup
  crash_restore refuse "*planner_restore RENAME TO planner*" "$COPY"
  [ "$CODE" -ne 0 ] || fail "сбой не отмечен кодом возврата"
  expect "$FIRST" new
}

# SSH оборвался после подтверждения: восстановление доходит до конца само.
test_restore_terminal_closed() {
  start backup
  close_terminal "$COPY"
  expect "$FIRST" old
}

# То же, но восстановление не удаётся: до конца доходит возврат.
test_restore_terminal_closed_on_failure() {
  start backup
  make_unusable_copy
  close_terminal "$COPY"
  expect "$FIRST" new
}

# Восстановление не удалось, а возврат прежних данных убит сразу после подмены базы.
test_restore_killed_during_rollback() {
  start backup
  make_unusable_copy
  crash_restore after "*planner_before RENAME TO planner*" "$COPY"
  script deploy.sh
  expect "$FIRST" new
}

# Копия читается, но схема в ней неизвестна коду: восстановление дойдёт до миграций и сорвётся.
make_unusable_copy() {
  local head
  head="$(query 'SELECT version_num FROM alembic_version')"
  query "UPDATE alembic_version SET version_num = 'unknown'"
  docker exec "$COMPOSE_PROJECT_NAME-db-1" pg_dump -U planner -d planner -Fc >"$COPY/db.dump"
  query "UPDATE alembic_version SET version_num = '$head'"
  (cd "$COPY" && sha256sum db.dump media.tar.gz >SHA256SUMS)
}

close_terminal() {
  (cd "$SERVER" && python3 - "$1") <<'PY' >>"$WORK/log" 2>&1
import os, pty, sys

pid, terminal = pty.fork()
if pid == 0:
    os.execv("./restore.sh", ["./restore.sh", sys.argv[1]])
seen = b""
while "останавливаю".encode() not in seen:
    chunk = os.read(terminal, 4096)
    seen += chunk
    if "введите имя".encode() in seen and b"\n" in seen.split("введите имя".encode())[1]:
        os.write(terminal, os.path.basename(sys.argv[1]).encode() + b"\n")
        seen = b""
os.close(terminal)
os.waitpid(pid, 0)
PY
}

# worker раньше перезапускался сам: остановка обнуляет счётчик, и за сбой это считать нельзя.
test_restore_after_worker_restart() {
  start backup
  docker exec "$COMPOSE_PROJECT_NAME-worker-1" python -c 'import os, signal; os.kill(1, signal.SIGTERM)'
  local second
  for ((second = 0; second < 60; second++)); do
    [ "$(api '{{.State.Status}} {{.RestartCount}}' worker)" != "running 1" ] || break
    sleep 1
  done
  [ "$second" -lt 60 ] || fail "worker не перезапустился сам"
  restore "$COPY"
  [ "$CODE" -eq 0 ] || fail "восстановление удалось, а код возврата $CODE"
  expect "$FIRST" old
}

# api отвечает, а worker падает при каждом запуске.
test_worker_crash_loop_is_detected() {
  start
  publish crashing
  script deploy.sh
  [ "$CODE" -ne 0 ] || fail "падения worker не замечены"
  expect "$FIRST" new
}

# Compose изредка сообщает об успехе, хотя ожидание /health закончилось по тайм-ауту.
test_unhealthy_api_is_detected() {
  start
  publish broken
  crash pretend "*$DIGEST* up * api" deploy.sh
  [ "$CODE" -ne 0 ] || fail "неисправная версия принята"
  expect "$FIRST" new
}

# Контейнеры не смогли бы прочитать secrets/: отказ до любых изменений.
test_wrong_group_is_refused() {
  start
  local before
  before="$(docker ps -q --no-trunc "${project_filter[@]}" | sort; cd "$SERVER"; find state backups -type f | sort)"
  publish second
  sed -i "s/^PLANNER_GID=.*/PLANNER_GID=$(($(id -g) + 1))/" "$SERVER/.env"
  script deploy.sh
  [ "$CODE" -ne 0 ] || fail "чужая группа принята"
  grep -q "укажите в .env PLANNER_GID=$(id -g)" "$WORK/log" || fail "нет понятного сообщения"
  [ "$before" = "$(docker ps -q --no-trunc "${project_filter[@]}" | sort; cd "$SERVER"; find state backups -type f | sort)" ] ||
    fail "сервер изменён"
  expect "$FIRST" new
}

# Порча на диске, которую pg_restore не замечает, и копия без сумм: отказ до любых изменений.
test_damaged_copy_is_refused() {
  start backup
  local size before
  before="$(docker ps -q --no-trunc "${project_filter[@]}" | sort)"
  size="$(stat -c %s "$COPY/db.dump")"
  dd if=/dev/zero of="$COPY/db.dump" bs=1 count=16 seek=$((size - 9000)) conv=notrunc 2>/dev/null
  restore "$COPY"
  [ "$CODE" -ne 0 ] || fail "повреждённая копия принята"
  grep -q "копия повреждена" "$WORK/log" || fail "нет понятного сообщения"
  rm "$COPY/SHA256SUMS"
  restore "$COPY"
  [ "$CODE" -ne 0 ] || fail "копия без сумм принята"
  [ "$before" = "$(docker ps -q --no-trunc "${project_filter[@]}" | sort)" ] || fail "контейнеры изменены"
  if [ -d "$SERVER/backups/before-restore" ] || [ -f "$SERVER/state/operation" ]; then
    fail "восстановление началось"
  fi
  expect "$FIRST" new
}

# Копия, из которой восстанавливают, не вытесняется защитной.
test_restore_keeps_its_source() {
  start backup
  echo "PLANNER_RESTORE_BACKUP_KEEP=1" >>"$SERVER/.env"
  restore "$COPY"
  expect "$FIRST" old
  COPY="$(echo "$SERVER"/backups/before-restore/2*)"
  restore "$COPY"
  [ -f "$COPY/db.dump" ] || fail "копия-источник удалена"
  expect "$FIRST" new
}

# Чистка образов без тега не должна лишать сервер прошлой версии и образа базы.
test_images_survive_prune() {
  start
  publish second
  script deploy.sh
  expect "$DIGEST" new
  # Ссылка, оставшаяся от сборки, на сервере образ не удержала бы.
  docker image rm "$BUILDS:first" >/dev/null
  # Только свой репозиторий: общая чистка задела бы чужие образы на этом компьютере.
  docker image ls --digests --format '{{.Tag}} {{.Repository}}@{{.Digest}}' "$REPOSITORY" |
    sed -n 's/^<none> //p' | xargs -r -n 1 docker image rm -f >/dev/null 2>&1 || true
  local image missing=""
  for image in "$DIGEST" "$FIRST" "${DB_IMAGE%@*}:local-current"; do
    docker image inspect "$image" >/dev/null 2>&1 || missing="$missing $image"
  done
  build_versions
  [ -z "$missing" ] || fail "образы удалены:$missing"
}

# Подмена изображений: обрыв на любом шаге, в том числе посреди самого возврата.
test_media_switch_interrupted() {
  local steps step dir="$WORK/media"
  # shellcheck disable=SC1091 # проверяется отдельно
  . "$SOURCES/lib.sh"
  [ -n "${MEDIA_SWITCH:-}" ] || fail "подмена не разбита на обратимые шаги"
  steps="$(wc -l <<<"$MEDIA_SWITCH")"
  for ((step = 0; step <= steps; step++)); do
    rm -rf "$dir"
    mkdir -p "$dir/a" "$dir/b" "$dir/.restore/a" "$dir/.restore/c"
    echo old | tee "$dir/a/1" >"$dir/b/1"
    echo new | tee "$dir/.restore/a/1" >"$dir/.restore/c/1"
    (cd "$dir" && head -n "$step" <<<"$MEDIA_SWITCH" | sh -e)
    # Возврат прервали сразу после первого действия и начали заново.
    (cd "$dir" && [ -d .before ] && find . -mindepth 1 -maxdepth 1 ! -name '.*' | head -n 1 | xargs -r rm -rf) || true
    (cd "$dir" && sh -ec "$MEDIA_ROLLBACK" && sh -ec "$MEDIA_ROLLBACK")
    [ "$(cd "$dir" && find . -type f | sort | xargs cat | tr '\n' ' ')$(cd "$dir" && echo .[!.]* *)" = "old old .[!.]* a b" ] ||
      fail "шаг $step: прежние изображения не вернулись"
  done
}

# --- Запуск ---

build_versions() {
  build first 'ENV VERSION=first'
  build second 'ENV VERSION=second'
  build broken 'RUN sed -i s,/health,/health-broken, /app/app/main.py'
  build crashing "RUN echo 'raise SystemExit(3)' > /app/app/worker.py"
  build slow "RUN printf '$(migration 'SELECT pg_sleep(25)')' > /app/alembic/versions/test.py"
}
build_versions

[ $# -gt 0 ] || mapfile -t all < <(declare -F | sed -n 's/^declare -f \(test_.*\)/\1/p')
failed=0
for name in "${@:-${all[@]}}"; do
  : >"$WORK/log"
  # Не в условии if: там set -e внутри теста не действовал бы.
  set +e
  (set -e; "$name")
  code=$?
  set -e
  if [ "$code" -eq 0 ]; then
    echo "ok    $name"
  else
    echo "FAIL  $name"
    [ -z "${VERBOSE:-}" ] || sed 's/^/      | /' "$WORK/log"
    failed=$((failed + 1))
  fi
done
echo "не прошло: $failed"
[ "$failed" -eq 0 ]
