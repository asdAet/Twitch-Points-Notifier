#!/usr/bin/env bash
# Обновление из Git и пересоздание контейнера бота с проверкой готовности.
# Запускать из каталога деплоя, где лежат compose.yaml и .env.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

ENV_FILE="${ENV_FILE:-.env}"
HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-120}"

die() {
  printf 'i.sh: %s\n' "$*" >&2
  exit 1
}

command -v git >/dev/null 2>&1 || die "не найден git"
command -v docker >/dev/null 2>&1 || die "не найден docker"
docker compose version >/dev/null 2>&1 || die "недоступен docker compose (v2)"

[[ -f "$ENV_FILE" ]] || die "файл ${ENV_FILE} не найден; создайте его из .env.example и заполните секреты"
[[ -r "$ENV_FILE" ]] || die "файл ${ENV_FILE} недоступен для чтения"

# Читаем .env как данные, не исполняя его и не печатая значения.
declare -A ENV_VALUES=()
line_no=0
while IFS= read -r line || [[ -n "$line" ]]; do
  line_no=$((line_no + 1))
  line="${line%$'\r'}"
  trimmed="${line#"${line%%[![:space:]]*}"}"
  [[ -z "$trimmed" || "${trimmed:0:1}" == "#" ]] && continue
  if [[ "$trimmed" =~ ^([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$ ]]; then
    key="${BASH_REMATCH[1]}"
    value="${BASH_REMATCH[2]}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ "${value:0:1}" == '"' ]]; then
      rest="${value:1}"
      [[ "$rest" == *'"'* ]] || die "${ENV_FILE}:${line_no}: незакрытая кавычка в ${key}"
      value="${rest%%\"*}"
      tail="${rest#*\"}"
      tail="${tail#"${tail%%[![:space:]]*}"}"
      [[ -z "$tail" || "${tail:0:1}" == "#" ]] || die "${ENV_FILE}:${line_no}: лишние символы после ${key}"
    elif [[ "${value:0:1}" == "'" ]]; then
      rest="${value:1}"
      [[ "$rest" == *"'"* ]] || die "${ENV_FILE}:${line_no}: незакрытая кавычка в ${key}"
      value="${rest%%\'*}"
      tail="${rest#*\'}"
      tail="${tail#"${tail%%[![:space:]]*}"}"
      [[ -z "$tail" || "${tail:0:1}" == "#" ]] || die "${ENV_FILE}:${line_no}: лишние символы после ${key}"
    else
      value="${value%%[[:space:]]#*}"
      value="${value%"${value##*[![:space:]]}"}"
    fi
    ENV_VALUES["$key"]="$value"
  elif [[ "$trimmed" =~ ^([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*$ ]]; then
    key="${BASH_REMATCH[1]}"
    ENV_VALUES["$key"]=""
  else
    die "${ENV_FILE}:${line_no}: некорректная строка (ожидается ИМЯ=значение)"
  fi
done < "$ENV_FILE"

BOT_TOKEN_VAL="${ENV_VALUES[BOT_TOKEN]:-}"
TELEGRAM_USER_ID_VAL="${ENV_VALUES[TELEGRAM_USER_ID]:-}"
MINER_API_KEY_VAL="${ENV_VALUES[MINER_API_KEY]:-}"

missing=()
[[ -n "$BOT_TOKEN_VAL" ]] || missing+=(BOT_TOKEN)
[[ -n "$TELEGRAM_USER_ID_VAL" ]] || missing+=(TELEGRAM_USER_ID)
[[ -n "$MINER_API_KEY_VAL" ]] || missing+=(MINER_API_KEY)
if (( ${#missing[@]} > 0 )); then
  die "в ${ENV_FILE} не заполнены обязательные переменные: ${missing[*]}"
fi

if [[ "$BOT_TOKEN_VAL" == *PASTE_TELEGRAM_BOT_TOKEN_HERE* || "$BOT_TOKEN_VAL" == "CHANGE_ME" ]]; then
  die "BOT_TOKEN содержит заглушку из .env.example"
fi
if [[ ! "$TELEGRAM_USER_ID_VAL" =~ ^[0-9]+$ ]]; then
  die "TELEGRAM_USER_ID должен быть числовым Telegram ID"
fi
if [[ "$MINER_API_KEY_VAL" == "CHANGE_ME" || "$MINER_API_KEY_VAL" == *PASTE* ]]; then
  die "MINER_API_KEY содержит заглушку из .env.example"
fi
if (( ${#MINER_API_KEY_VAL} < 32 )); then
  die "MINER_API_KEY должен быть не короче 32 символов"
fi

if [[ ! "$HEALTH_TIMEOUT_SECONDS" =~ ^[0-9]+$ ]] || (( HEALTH_TIMEOUT_SECONDS < 1 )); then
  die "HEALTH_TIMEOUT_SECONDS должен быть целым числом больше 0"
fi

# Скрываем значения секретов из .env в выводе логов при ошибке.
sanitize_stream() {
  local line secret
  while IFS= read -r line || [[ -n "$line" ]]; do
    for secret in "$BOT_TOKEN_VAL" "$TELEGRAM_USER_ID_VAL" "$MINER_API_KEY_VAL"; do
      if [[ -n "$secret" ]]; then
        line="${line//"$secret"/[REDACTED]}"
      fi
    done
    printf '%s\n' "$line"
  done
}

print_failure_logs() {
  printf 'i.sh: состояние контейнера:\n' >&2
  docker compose ps -a twitch-points-bot >&2 2>&1 || true
  printf 'i.sh: последние логи (значения секретов из .env скрыты):\n' >&2
  docker compose logs --tail 80 twitch-points-bot 2>&1 | sanitize_stream >&2 || true
}

git pull

docker compose config -q || die "некорректная конфигурация compose.yaml или ${ENV_FILE}"

if ! docker compose up -d --build --no-deps --force-recreate twitch-points-bot; then
  printf 'i.sh: не удалось пересобрать или запустить контейнер.\n' >&2
  print_failure_logs
  exit 1
fi

SECONDS=0
deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
last_status="unknown"
while :; do
  container_id="$(docker compose ps -a -q twitch-points-bot 2>/dev/null || true)"
  if [[ -n "$container_id" ]]; then
    last_status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container_id" 2>/dev/null || printf 'unknown')"
  else
    last_status="missing"
  fi

  case "$last_status" in
    healthy)
      printf 'i.sh: twitch-points-bot запущен, healthcheck пройден.\n'
      exit 0
      ;;
    unhealthy|exited|dead)
      printf 'i.sh: контейнер в состоянии %s.\n' "$last_status" >&2
      print_failure_logs
      exit 1
      ;;
  esac

  if (( SECONDS >= deadline )); then
    printf 'i.sh: healthcheck не пройден за %s с (последнее состояние: %s).\n' "$HEALTH_TIMEOUT_SECONDS" "$last_status" >&2
    print_failure_logs
    exit 1
  fi
  sleep 2
done
