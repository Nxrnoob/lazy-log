#!/usr/bin/env bash
# Optional debounced trigger for git post-commit hooks or systemd user timers.
# Usage: /path/to/lazy-log/scripts/post-commit-notify.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCK_FILE="/tmp/lazy-log-notify.stamp"
COOLDOWN_SEC=600  # 10 minutes

now=$(date +%s)
if [[ -f "$LOCK_FILE" ]]; then
  last=$(cat "$LOCK_FILE" 2>/dev/null || echo 0)
  if (( now - last < COOLDOWN_SEC )); then
    exit 0
  fi
fi
echo "$now" > "$LOCK_FILE"

cd "$APP_DIR"
PYTHONPATH="$APP_DIR/src" python3 -m lazy_log.orchestrator \
  --config "$APP_DIR/config.yaml" \
  --notify \
  --since "today" >> "$APP_DIR/logs/notify.log" 2>&1
