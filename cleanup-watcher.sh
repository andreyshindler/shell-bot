#!/bin/sh
# Runs on the HOST (not in the container, which has no docker access) as komodo,
# who is in the docker group. Triggered every ~15s by cleanup-watcher.timer.
#
# Two jobs:
#   1. Refresh .cleanup-status.txt — the disk + docker-reclaimable report that
#      shell_bot's /cleanup shows.
#   2. Run the cleanup actions /cleanup queued to .cleanup-request — ONLY from a
#      fixed safe allowlist (docker build cache, dangling images, stopped
#      containers). NEVER volumes, NEVER `image -a`, NEVER apt/journal (those
#      need root). So no database or app data can be removed. Reports freed
#      space to the bot's chat via Telegram's HTTP API.
set -eu
cd "$(dirname "$0")"

PROJECTS=/home/komodo/projects
STATUS="$PROJECTS/.cleanup-status.txt"
REQUEST="$PROJECTS/.cleanup-request"
LOG=cleanup-watcher.log

# BOT_TOKEN / ALLOWED_USER_ID come from .env (same file docker compose reads).
set -a
[ -f .env ] && . ./.env
set +a

notify() {
    if [ -n "${BOT_TOKEN:-}" ] && [ -n "${ALLOWED_USER_ID:-}" ]; then
        curl -s -X POST "https://api.telegram.org/bot${BOT_TOKEN}/sendMessage" \
            -d "chat_id=${ALLOWED_USER_ID}" \
            --data-urlencode "text=$1" \
            >/dev/null 2>&1 || true
    fi
}

# The whole allowlist lives here. An id that is not one of these returns 3 and is
# reported as unknown — nothing else can ever run.
run_action() {
    case "$1" in
        builder)    docker builder prune -f ;;
        images)     docker image prune -f ;;
        containers) docker container prune -f ;;
        docker-safe)
            echo "== build cache =="; docker builder prune -f
            echo "== dangling images =="; docker image prune -f
            echo "== stopped containers =="; docker container prune -f ;;
        *) return 3 ;;
    esac
}

# --- 1. process queued cleanup requests (claim the file atomically first) ---
if [ -f "$REQUEST" ]; then
    QUEUE="$REQUEST.processing"
    if mv "$REQUEST" "$QUEUE" 2>/dev/null; then
        while IFS= read -r LINE; do
            ACTION=$(printf '%s' "$LINE" | tr -d '[:space:]')
            [ -z "$ACTION" ] && continue
            BEFORE=$(df -P / | awk 'NR==2{print $4}')
            echo "=== $(date -Iseconds) cleanup $ACTION ===" >>"$LOG"
            if OUT=$(run_action "$ACTION" 2>&1); then RC=0; else RC=$?; fi
            echo "$OUT" >>"$LOG"
            if [ "$RC" -eq 3 ]; then
                notify "⚠️ cleanup: unknown action '$ACTION'"
            elif [ "$RC" -ne 0 ]; then
                notify "❌ cleanup $ACTION failed:
$(echo "$OUT" | tail -c 1000)"
            else
                AFTER=$(df -P / | awk 'NR==2{print $4}')
                FREED=$(( (AFTER - BEFORE) / 1024 ))
                [ "$FREED" -lt 0 ] && FREED=0
                RECLAIMED=$(echo "$OUT" | grep -i 'reclaimed' | tail -4)
                notify "🧼 cleanup $ACTION done — ~${FREED} MB freed on /
${RECLAIMED}"
            fi
        done < "$QUEUE"
        rm -f "$QUEUE"
    fi
fi

# --- 2. refresh the disk report snapshot ---
{
    echo "Disk (/):"
    df -h /
    echo
    echo "Docker reclaimable:"
    docker system df
} > "$STATUS.tmp" 2>&1 && mv "$STATUS.tmp" "$STATUS"
