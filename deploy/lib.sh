# shellcheck shell=bash disable=SC2034 # часть переменных нужна только скриптам, которые подключают файл
# Общая часть скриптов выгрузки. Отдельно не запускается.
#
# Скрипт могут оборвать в любой момент: kill, выключение, тайм-аут, обрыв SSH. Поэтому состояние
# хранится в state/ и меняется только целыми файлами:
#   current, previous   digest рабочей и прошлой версии; запись current завершает выгрузку
#   compose/<sha>.yml   compose.prod.yml, с которым версия заработала
#   failed              версии, которые не заработали
#   operation           незаконченная операция; пишется до первого изменения:
#     deploy            выгрузка: рабочей остаётся current, её и нужно запустить
#     restore           восстановление: возвращаем прежние данные
#     restore-finish    данные уже заменены и проверены: осталось запустить сервер и убрать прежние
# Что бы ни случилось, порядок наводит одна функция — recover. Её вызывают и сам скрипт при сбое, и
# deploy.sh, backup.sh и restore.sh в начале работы. Повторный вызов безопасен.
set -euo pipefail
# Копии базы и журналы сбоев содержат личные данные.
umask 077
# Закрытый терминал не должен оборвать операцию на середине.
trap '' HUP PIPE

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
STATE="$ROOT/state"
BACKUPS="$ROOT/backups"
FAILURE_LOG="$STATE/last-failure.log"
MAIN_COMPOSE="$ROOT/compose.prod.yml"
# Файл и образ, с которыми работает compose().
COMPOSE_YML="$MAIN_COMPOSE"
API_IMAGE=""
PROJECT=""
# Последняя сделанная копия.
BACKUP=""
# Настройки из .env и окружения, ИМЯ=значение по строкам. Заполняет check_settings.
SETTINGS=""
# Ход скачивания и запуска журнал только засоряет; ошибки видны и так.
COMPOSE_PROGRESS=quiet
# Номер дескриптора терминала, если обычный вывод направлен в файл.
TERMINAL=""

# Неудачный вывод — не повод прерваться: терминала может уже не быть.
log() {
  local line
  line="$(date '+%F %T') $*"
  { printf '%s\n' "$line"; } 2>/dev/null || true
  [ -z "$TERMINAL" ] || { printf '%s\n' "$line" >&"$TERMINAL"; } 2>/dev/null || true
}
die() { log "ОШИБКА: $*" >&2; exit 1; }

# setting <имя> <значение по умолчанию>
setting() {
  local value
  value="$(sed -n "s/^$1=//p" <<<"$SETTINGS")"
  printf '%s' "${value:-$2}"
}

compose() {
  PLANNER_API_IMAGE="$API_IMAGE" docker compose --progress "$COMPOSE_PROGRESS" \
    --project-directory "$ROOT" --env-file "$ROOT/.env" -f "$COMPOSE_YML" "$@"
}

# --- Состояние ---

read_state() { [ ! -f "$STATE/$1" ] || cat "$STATE/$1"; }

# Содержимое — со стандартного ввода. Файл заменяется целиком и уже записанным на диск: ни обрыв, ни
# нехватка места не оставят его пустым.
save_state() {
  cat >"$STATE/$1.new" && sync "$STATE/$1.new" && mv "$STATE/$1.new" "$STATE/$1" && sync "$(dirname "$STATE/$1")"
}
write_state() { printf '%s\n' "$2" | save_state "$1"; }
clear_operation() { rm -f "$STATE/operation" && sync "$STATE"; }

version_compose() { printf 'compose/%s.yml' "${1##*:}"; }

# Рабочая версия вместе с файлом, с которым она работала.
use_current_version() {
  API_IMAGE="$(read_state current)"
  [ -n "$API_IMAGE" ] || return 1
  COMPOSE_YML="$STATE/$(version_compose "$API_IMAGE")"
  [ -f "$COMPOSE_YML" ] || COMPOSE_YML="$MAIN_COMPOSE"
}

# --- Подготовка ---

check_settings() {
  local mode name output
  mode="$(stat -c %a "$ROOT/.env")"
  [ "$mode" = 600 ] || die "у .env права $mode, а нужны 600: chmod 600 $ROOT/.env"
  # Compose заменил бы $ значением переменной, а в сообщении об ошибке показал бы сам секрет.
  # shellcheck disable=SC2016 # знак $ здесь — искомый символ
  name="$(sed -n 's/^\([A-Za-z_0-9]*\)=.*\$.*/\1/p' "$ROOT/.env" | tr '\n' ' ')"
  [ -z "$name" ] || die "в .env нельзя использовать знак \$: $name"
  # По той же причине сообщения Compose не выводятся, только имена незаданных переменных.
  if ! output="$(API_IMAGE="${API_IMAGE:-check}" compose config 2>&1)"; then
    name="$(grep -oE 'required variable [A-Z_]+' <<<"$output" | sort -u | sed 's/.* //' | tr '\n' ' ')" || true
    [ -z "$name" ] || die "в .env не заданы: $name"
    die "настройки не приняты: проверьте формат .env и compose.prod.yml"
  fi
  PROJECT="$(sed -n 's/^name: //p' <<<"$output")"
  [ -n "$PROJECT" ] || die "не удалось определить имя проекта"
  # .env разбирает сам Compose: кавычки и комментарии скрипты понимают так же, как он.
  SETTINGS="$(API_IMAGE="${API_IMAGE:-check}" compose config --environment 2>/dev/null)" ||
    die "не удалось прочитать настройки"
  for name in PLANNER_HEALTH_TIMEOUT_S PLANNER_BACKUP_KEEP PLANNER_DEPLOY_BACKUP_KEEP \
    PLANNER_RESTORE_BACKUP_KEEP; do
    [[ "$(setting "$name" 1)" =~ ^[1-9][0-9]*$ ]] || die "$name в .env должно быть целым числом больше нуля"
  done
}

# Контейнеры читают secrets/ по группе PLANNER_GID. С чужой группой worker падал бы при каждом запуске.
check_secrets_group() {
  local group expected
  # Без каталога его создал бы Docker, от root.
  [ -d "$ROOT/secrets" ] || mkdir -m 750 "$ROOT/secrets"
  group="$(stat -c %g "$ROOT/secrets")"
  expected="$(setting PLANNER_GID 1000)"
  [ "$group" = "$expected" ] ||
    die "группа каталога secrets — $group, а PLANNER_GID — $expected: укажите в .env PLANNER_GID=$group"
}

prepare() {
  local tool
  for tool in docker flock tar gzip sed grep date tr stat sync sha256sum; do
    command -v "$tool" >/dev/null || die "не найдена программа $tool"
  done
  docker compose version >/dev/null 2>&1 || die "не найден плагин docker compose"
  docker info >/dev/null 2>&1 || die "Docker не отвечает, или у пользователя $(id -un) нет к нему доступа"
  [ -f "$ROOT/.env" ] || die "нет файла $ROOT/.env, образец — .env.example"
  check_settings
  check_secrets_group
  mkdir -p "$STATE/compose" "$BACKUPS"
}

# Блокировка общая для всех скриптов; снимается сама, когда процесс завершился.
# Аргумент — сколько секунд ждать.
lock() {
  exec 9>"$STATE/lock"
  flock -w "$1" 9
}

# --- База и изображения ---

# --no-recreate: изменённый в .env образ базы здесь не применяется.
start_storage() { compose up -d --no-deps --no-recreate --wait --wait-timeout 180 db redis; }

sql() { compose exec -T db psql -U planner -d "${2:-postgres}" -v ON_ERROR_STOP=1 -qAtc "$1" </dev/null; }

# Список баз, по одной в строке. Сбой запроса отличается от отсутствия базы кодом возврата.
list_databases() { sql "SELECT datname FROM pg_database"; }

# Делает рабочей базу $1, а прежнюю сохраняет под именем $2. Оба переименования — одна транзакция.
# Повторы нужны, если между закрытием соединений и переименованием кто-то успел подключиться.
switch_databases() {
  local attempt
  for ((attempt = 0; attempt < 5; attempt++)); do
    compose exec -T db psql -U planner -d postgres -v ON_ERROR_STOP=1 -qAt -o /dev/null \
      -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('planner', '$1')" \
      -c "BEGIN; ALTER DATABASE planner RENAME TO $2; ALTER DATABASE $1 RENAME TO planner; COMMIT" \
      </dev/null && return 0
    sleep 1
  done
  return 1
}

# Команда в одноразовом контейнере с томом media.
in_media() { compose run --rm --no-deps -T migrate sh -ec "cd /data/media; $1"; }

# Новые изображения лежат в .restore. Прежние сначала уходят в .before.partial; имя .before каталог
# получает, когда ушли все, и только потом на их место встают новые.
MEDIA_SWITCH='mkdir .before.partial
  find . -mindepth 1 -maxdepth 1 ! -name .before.partial ! -name .restore -exec mv -t .before.partial {} +
  mv .before.partial .before
  find .restore -mindepth 1 -maxdepth 1 -exec mv -t . {} +
  rmdir .restore
  sync -f .'
# .before есть — снаружи только новые. Есть .before.partial — снаружи только прежние.
MEDIA_ROLLBACK='if [ -d .before ]; then
    find . -mindepth 1 -maxdepth 1 ! -name .before ! -name .restore -exec rm -rf {} +
    mv .before .before.partial
  fi
  if [ -d .before.partial ]; then
    find .before.partial -mindepth 1 -maxdepth 1 -exec mv -t . {} +
    rmdir .before.partial
  fi
  rm -rf .restore'

# --- Копии ---

# Копия базы. Читается целиком, а не только оглавление: иначе обрезанный файл прошёл бы проверку.
dump_database() {
  compose exec -T db pg_dump -U planner -d planner -Fc </dev/null >"$1" || return 1
  check_dump "$1"
}

check_dump() {
  local contents
  [ -s "$1" ] || return 1
  contents="$(compose exec -T db pg_restore --list <"$1")" || return 1
  grep -q 'TABLE DATA public alembic_version' <<<"$contents" || return 1
  compose exec -T db pg_restore -f /dev/null <"$1"
}

dump_media() {
  # Код 1 у tar — файл изменился или исчез во время чтения: сервер в это время работает.
  in_media 'tar --exclude="./.restore" --exclude="./.before*" -czf - . || [ $? -eq 1 ]' </dev/null >"$1" ||
    return 1
  tar -tzf "$1" >/dev/null
}

# Суммы файлов копии лежат рядом с ними. Дамп может читаться и после порчи на диске: сжатие замечает
# не всё, и тогда испорченным оказался бы текст внутри.
verify_copy() {
  local file
  [ -f "$1/SHA256SUMS" ] || die "в копии нет файла SHA256SUMS, проверить её нельзя; ничего не изменено"
  for file in db.dump media.tar.gz; do
    [ ! -f "$1/$file" ] || grep -q "  $file\$" "$1/SHA256SUMS" ||
      die "в SHA256SUMS нет суммы $file; ничего не изменено"
  done
  (cd "$1" && sha256sum --check --strict --status SHA256SUMS) ||
    die "копия повреждена: суммы файлов не совпали с SHA256SUMS; ничего не изменено"
}

# make_backup <вид> [media]. Кладёт копию в backups/<вид>/<время>/, путь — в BACKUP.
# Имя каталог получает после проверки и записи на диск: недописанная копия не сойдёт за готовую.
make_backup() {
  local dir part
  dir="$BACKUPS/$1/$(date -u +%Y%m%dT%H%M%SZ)"
  part="$BACKUPS/$1/.partial"
  rm -rf "$part"
  mkdir -p "$part" || return 1
  if ! dump_database "$part/db.dump" || { [ "${2:-}" = media ] && ! dump_media "$part/media.tar.gz"; }; then
    rm -rf "$part"
    return 1
  fi
  (cd "$part" && sha256sum -- * >SHA256SUMS) || return 1
  sync "$part"/* "$part" && mv "$part" "$dir" && sync "$BACKUPS/$1" || return 1
  BACKUP="$dir"
}

# rotate_backups <вид> <сколько хранить> [какую не удалять]. Только что сделанная копия остаётся всегда:
# имена — время в UTC, и если часы раньше спешили, она окажется не последней.
rotate_backups() {
  local old
  find "$BACKUPS/$1" -mindepth 1 -maxdepth 1 -type d -name '2*' | sort -r | tail -n "+$(($2 + 1))" |
    while read -r old; do
      [ "$old" = "$BACKUP" ] || [ "$old" = "${3:-}" ] || rm -rf "$old"
    done
}

# --- Образы ---

# Образ, скачанный по digest, тега не имеет, и чистка сервера его удалит: вернуть версию или заново
# создать контейнер базы без реестра было бы нельзя. Поэтому рабочему образу ставится тег
# local-current, а тому, что был до него, — local-previous.
pin_image() {
  local repository="${1%@*}" id pinned
  id="$(docker image inspect -f '{{.Id}}' "$1" 2>/dev/null)" || return 0
  pinned="$(docker image inspect -f '{{.Id}}' "$repository:local-current" 2>/dev/null)" || pinned=""
  [ "$id" != "$pinned" ] || return 0
  [ -z "$pinned" ] || docker tag "$repository:local-current" "$repository:local-previous"
  docker tag "$1" "$repository:local-current"
}

# У базы важен образ, с которым контейнер работает, а не записанный в .env.
pin_images() {
  local current database
  current="$(read_state current)"
  [ -z "$current" ] || pin_image "$current" || log "ВНИМАНИЕ: не удалось пометить образ api"
  database="$(compose ps -aq db)"
  [ -z "$database" ] || pin_image "$(docker inspect -f '{{.Config.Image}}' "$database")" ||
    log "ВНИМАНИЕ: не удалось пометить образ базы"
}

# --- Запуск и наведение порядка ---

# Контейнер worker, его состояние и число перезапусков; пусто, если контейнера нет.
worker_state() {
  local id
  id="$(compose ps -aq worker)"
  [ -z "$id" ] || printf '%s %s' "$id" "$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$id")"
}

# Запускает api, ждёт /health, затем worker. Вывод контейнеров в общий журнал не попадает:
# сообщение об ошибке настроек может содержать их значения.
start_app() {
  local started second
  compose up -d --no-deps --wait --wait-timeout "$(setting PLANNER_HEALTH_TIMEOUT_S 180)" api || return 1
  # Коду возврата --wait верить нельзя: по тайм-ауту он иногда сообщает об успехе.
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -aq api)")" = healthy ] || return 1
  compose up -d --no-deps worker || return 1
  # У worker нет /health: упавший при запуске Docker перезапускает, это видно по счётчику.
  # Начальное значение берётся после запуска: от прежних перезапусков там может быть не ноль, а
  # остановка и новый запуск его обнуляют.
  started="$(worker_state)"
  [[ "$started" == *" running "* ]] || return 1
  for ((second = 0; second < 15; second++)); do
    sleep 1
    [ "$(worker_state)" = "$started" ] || return 1
  done
}

# Скрипт могли убить, а контейнер с миграцией или распаковкой продолжает работать. Вторую такую
# задачу рядом запускать нельзя, а оборвать первую — значит гадать, что она успела.
wait_tasks() {
  local second id
  local filter=(--filter "label=com.docker.compose.project=$PROJECT"
    --filter "label=com.docker.compose.service=migrate")
  for ((second = 0; second < 60; second += 2)); do
    id="$(docker ps -q "${filter[@]}")" || return 1
    if [ -z "$id" ]; then
      for id in $(docker ps -aq "${filter[@]}"); do docker rm "$id" >/dev/null 2>&1 || true; done
      return 0
    fi
    [ "$second" -ne 0 ] || log "ещё работает задача прошлого запуска (миграция или media), жду"
    sleep 2
  done
  log "задача прошлого запуска не закончилась; следующий запуск проверит снова"
  return 1
}

# Запущены ли api и worker на рабочей версии. Отсутствующий контейнер расхождением не считается:
# его мог убрать человек.
app_matches() {
  local service id
  for service in api worker; do
    id="$(compose ps -aq "$service")" || return 1
    [ -z "$id" ] || [ "$(docker inspect -f '{{.Config.Image}}' "$id")" = "$API_IMAGE" ] || return 1
  done
}

# Возвращает прежние данные; что для этого нужно, видно по самим базам и каталогам.
rollback_data() {
  local databases
  start_storage && databases="$(list_databases)" || return 1
  if grep -qx planner_before <<<"$databases"; then
    if grep -qx planner <<<"$databases"; then
      sql "DROP DATABASE IF EXISTS planner_restore WITH (FORCE)" || return 1
      switch_databases planner_before planner_restore || return 1
    else
      sql "ALTER DATABASE planner_before RENAME TO planner" || return 1
    fi
  fi
  sql "DROP DATABASE IF EXISTS planner_restore WITH (FORCE)" || return 1
  in_media "$MEDIA_ROLLBACK" </dev/null
}

# Удаляет прежние данные, когда новые уже работают.
drop_old_data() {
  sql "DROP DATABASE IF EXISTS planner_before WITH (FORCE)" && in_media 'rm -rf .before .restore' </dev/null
}

# Приводит сервер в порядок после незаконченной операции. Если её не было, только сверяет версии.
# Код 1 — продолжать нельзя: данные не в порядке. Код 2 — данные в порядке, но рабочая версия не
# запускается, например не понимает новую схему: копировать базу и ставить другую версию можно.
recover() {
  local operation
  operation="$(read_state operation)"
  wait_tasks || return 1
  if ! use_current_version; then
    # Первая же выгрузка не удалась: возвращаться не к чему.
    [ -n "$operation" ] || return 0
    API_IMAGE=none compose stop api worker || return 1
    clear_operation
    return
  fi
  if [ -z "$operation" ]; then
    ! app_matches || return 0
    log "работает не та версия, что записана рабочей; возвращаю $API_IMAGE"
    write_state operation deploy || return 1
  else
    log "навожу порядок после незаконченной операции: $operation"
  fi
  if [ "$operation" = restore ]; then
    compose stop api worker && rollback_data && write_state operation deploy || return 1
  fi
  start_storage || return 1
  start_app || return 2
  if [ "$operation" = restore-finish ] && ! drop_old_data; then
    # Сервер уже работает с новыми данными, а уборку повторит следующий запуск.
    log "ВНИМАНИЕ: прежние данные пока не удалены"
    return 0
  fi
  clear_operation
}
