#!/usr/bin/env bash
# Обвязка для Custom Product Pages (CPP): раскладывает ключ и вызывает нужный скрипт.
set -euo pipefail

CPP_SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
SCRIPTS_DIR="$(cd "$CPP_SCRIPTS/.." && pwd)"
source "$SCRIPTS_DIR/lib/paths.sh"
source "$SCRIPTS_DIR/load_account_config.sh"

ACTION="${CPP_ACTION:?не задано CPP_ACTION}"
log_step "CPP: $ACTION"

STATUS=0
case "$ACTION" in
  sync)
    python3 "$CPP_SCRIPTS/sync.py" --out "$PREPARED_DIR/cpp-state.json"
    ;;

  upload)
    OVERWRITE=()
    [[ "${CPP_OVERWRITE:-no}" == "yes" ]] && OVERWRITE=(--overwrite)
    python3 "$CPP_SCRIPTS/upload.py" \
      --plan "${CPP_PLAN:?не задан план CPP}" \
      "${OVERWRITE[@]}" || STATUS=$?
    ;;

  edit|toggle|delete)
    ARGS=(--page "${CPP_PAGE_ID:?не задан page_id}")
    [[ -n "${CPP_NAME:-}" ]] && ARGS+=(--name "$CPP_NAME")
    [[ -n "${CPP_VISIBLE:-}" ]] && ARGS+=(--visible "$CPP_VISIBLE")
    python3 "$CPP_SCRIPTS/manage.py" "$ACTION" "${ARGS[@]}" || STATUS=$?
    ;;

  *)
    echo "ERROR: неизвестное действие CPP «$ACTION»" >&2
    exit 1
    ;;
esac

if [[ "$ACTION" != "sync" ]]; then
  log_step "Перечитываем список CPP"
  python3 "$CPP_SCRIPTS/sync.py" --out "$PREPARED_DIR/cpp-state.json" || true
fi

exit "$STATUS"
