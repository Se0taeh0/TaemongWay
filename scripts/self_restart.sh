#!/usr/bin/env bash
set -euo pipefail

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

BASE="${RELAY_BASE:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
GUARD="$BASE/scripts/restart_guard.py"
SERVICE="${RELAY_SERVICE:-taemong-relay.service}"
UNIT="taemong-relay-self-restart"
if [ -n "${RELAY_DATA_DIR:-}" ]; then
  DATA_DIR="$RELAY_DATA_DIR"
elif [ -n "${RELAY_DATA:-}" ]; then
  if [[ "$RELAY_DATA" = /* ]]; then
    DATA_DIR="$RELAY_DATA"
  else
    DATA_DIR="$BASE/$RELAY_DATA"
  fi
else
  DATA_DIR="$BASE/data"
fi

MODE="schedule"
ROOM=""
DELAY="2"
WAIT_TIMEOUT="${RELAY_RESTART_WAIT_TIMEOUT:-900}"
FORCE=0
POSITIONAL=()

while [ $# -gt 0 ]; do
  case "$1" in
    --worker) MODE="worker"; shift ;;
    --force) FORCE=1; shift ;;
    --delay) DELAY="${2:-2}"; shift 2 ;;
    --wait-timeout) WAIT_TIMEOUT="${2:-900}"; shift 2 ;;
    --service) SERVICE="${2:-taemong-relay.service}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:-$DATA_DIR}"; shift 2 ;;
    --room) ROOM="${2:-}"; shift 2 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done

if [ "${#POSITIONAL[@]}" -ge 1 ] && [ -z "$ROOM" ]; then
  ROOM="${POSITIONAL[0]}"
fi
if [ "${#POSITIONAL[@]}" -ge 2 ]; then
  DELAY="${POSITIONAL[1]}"
fi

if [ "$MODE" = "worker" ]; then
  if ! [[ "$DELAY" =~ ^[0-9]+$ ]] || [ "$DELAY" -lt 0 ] || [ "$DELAY" -gt 30 ]; then DELAY=2; fi
else
  if ! [[ "$DELAY" =~ ^[0-9]+$ ]] || [ "$DELAY" -lt 1 ] || [ "$DELAY" -gt 30 ]; then DELAY=2; fi
fi
if ! [[ "$WAIT_TIMEOUT" =~ ^[0-9]+$ ]] || [ "$WAIT_TIMEOUT" -lt 1 ] || [ "$WAIT_TIMEOUT" -gt 3600 ]; then
  WAIT_TIMEOUT=900
fi
case "$SERVICE" in
  taemong-relay.service|telegram-agent-relay.service) ;;
  *) echo "unsupported service: $SERVICE" >&2; exit 2 ;;
esac
case "$DATA_DIR" in
  -*|"") echo "invalid data dir: $DATA_DIR" >&2; exit 2 ;;
esac

DB="$DATA_DIR/state.db"
LOCK="$DATA_DIR/restart.lock"

if [ "$MODE" = "worker" ]; then
  ARGS=(worker --db "$DB" --lock "$LOCK" --service "$SERVICE" --delay "$DELAY" --wait-timeout "$WAIT_TIMEOUT")
  if [ "$FORCE" -eq 1 ]; then ARGS+=(--force); fi
  exec /usr/bin/python3 -I -B "$GUARD" "${ARGS[@]}"
fi

STATE_ARGS=(schedule-state --db "$DB" --lock "$LOCK" "--room=$ROOM" --wait-timeout "$WAIT_TIMEOUT")
if [ "$FORCE" -eq 1 ]; then STATE_ARGS+=(--force); fi
STATE_STATUS=$(/usr/bin/python3 -I -B "$GUARD" "${STATE_ARGS[@]}")

if [ "$STATE_STATUS" = "held" ] || systemctl --user is-active --quiet "${UNIT}.service"; then
  echo "restart already pending for ${SERVICE} (coalesced; unit=${UNIT}.service)"
  exit 0
fi

systemctl --user reset-failed "${UNIT}.service" 2>/dev/null || true

WORKER_CMD=(
  /usr/bin/python3 -I -B "$GUARD" worker
  --db "$DB"
  --lock "$LOCK"
  --service "$SERVICE"
  --delay "$DELAY"
  --wait-timeout "$WAIT_TIMEOUT"
)
if [ "$FORCE" -eq 1 ]; then WORKER_CMD+=(--force); fi

if ! systemd-run --user --no-block --collect \
  --unit="$UNIT" \
  "${WORKER_CMD[@]}" >/dev/null 2>&1; then
  if systemctl --user is-active --quiet "${UNIT}.service"; then
    echo "restart already pending for ${SERVICE} (coalesced; unit=${UNIT}.service)"
    exit 0
  fi
  /usr/bin/python3 -I -B "$GUARD" clear-pending --db "$DB" >/dev/null 2>&1 || true
  echo "failed to schedule restart worker for ${SERVICE}" >&2
  exit 1
fi

echo "scheduled safe restart for ${SERVICE} (delay=${DELAY}s, wait_timeout=${WAIT_TIMEOUT}s, unit=${UNIT}.service)"
