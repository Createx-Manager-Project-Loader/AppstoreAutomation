#!/usr/bin/env bash
# Первая заливка: карточка приложения, которого в сторе ещё нет.
#
# Порядок важен. Сначала раскладываются файлы из листинга — если в нём дыры,
# прогон останавливается здесь, до единого обращения к Apple. Потом deliver
# заливает тексты и скриншоты. И только после этого прямыми вызовами API
# доставляется то, до чего deliver не дотягивается: цена, страны, анкета
# рейтинга, права на контент, рекламный идентификатор.
#
# Порядок трёх последних шагов не переставляется. deliver создаёт версию и
# карточку — без них прямым вызовам нечего править. Подписки идут после цены
# и стран приложения: доступность продукта по странам берётся из них, а без
# доступности Apple не даёт поставить продукту цену.
set -euo pipefail

FIRST_RELEASE_SCRIPTS="$(cd "$(dirname "$0")/.." && pwd)"
source "$FIRST_RELEASE_SCRIPTS/lib/paths.sh"
# Раскладывает ключ из секрета в файл и выставляет ASC_KEY_ID / ASC_ISSUER_ID /
# ASC_KEY_PATH / APP_IDENTIFIER — те же имена, что у обычных прогонов.
source "$FIRST_RELEASE_SCRIPTS/load_account_config.sh"

FIRST_RELEASE_DIR="${FIRST_RELEASE_DIR:-$PREPARED_DIR/first-release}"
LISTING_PATH="${FIRST_RELEASE_LISTING:-$REPO_ROOT/app_store_listing.yml}"

if [[ ! -f "$LISTING_PATH" ]]; then
  log_error "Нет файла листинга: $LISTING_PATH"
  log_error "Его собирает разработчик скиллом setup-store-legal и приносит ПМ в консоль."
  exit 1
fi

log_step "Первая заливка"
log_info "Листинг: $LISTING_PATH"
log_info "Приложение: ${APP_IDENTIFIER:-<не задано>}"

# 1. Листинг → раскладка для deliver. Падает, если есть неподтверждённые поля.
log_step "Шаг 1/6: раскладка метаданных из листинга"
rm -rf "$FIRST_RELEASE_DIR"
python3 "$SCRIPT_DIR/first_release/build_metadata.py" "$LISTING_PATH" --out "$FIRST_RELEASE_DIR"

# 2. Снимок карточки, основной язык и защита заполненных полей. Снимок
#    снимается всегда, даже когда карточка пустая: способ вернуть назад
#    выдаётся ДО изменения. Если заливаются только подписки (без версии,
#    скриншотов приложения и полей карточки), редактируемая версия iOS не нужна.
NEED_VERSION="$(python3 - <<'PY' "$LISTING_PATH"
import os, sys, yaml
sys.path.insert(0, os.path.join(os.environ["SCRIPT_DIR"], "first_release"))
from guard import needs_editable_version
loaded = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
print("yes" if needs_editable_version(loaded, bool(os.environ.get("SCREENSHOTS_ZIP_URL", "").strip())) else "no")
PY
)"
if [[ "${FIRST_RELEASE_OVERWRITE:-no}" == "yes" && "$NEED_VERSION" == "yes" ]]; then
  python3 "$SCRIPT_DIR/ensure_editable_app_store_version.py"
fi

log_step "Шаг 2/6: снимок карточки и сверка с тем, что уже в сторе"
SNAPSHOT_PATH="$PREPARED_DIR/first-release-snapshot.json"
PLAN_PATH="$PREPARED_DIR/first-release-plan.json"
python3 "$SCRIPT_DIR/first_release/guard.py" \
  --listing "$LISTING_PATH" \
  --out "$SNAPSHOT_PATH" \
  --metadata "$FIRST_RELEASE_DIR/metadata" \
  --plan "$PLAN_PATH"

# 3. deliver: тексты карточки, категории, контакты ревью.
#    Идёт ДО скриншотов: обновляет имя приложения до создания локализаций версии.
SKIP_DELIVER="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['skip_deliver'])" "$PLAN_PATH")"
if [[ "$SKIP_DELIVER" == "True" ]]; then
  log_step "Шаг 3/6: заливка карточки через deliver пропущена"
else
log_step "Шаг 3/6: заливка карточки через deliver"
export FIRST_RELEASE_METADATA_PATH="$FIRST_RELEASE_DIR/metadata"
unset FIRST_RELEASE_SCREENSHOTS_PATH || true
FIRST_RELEASE_RELEASE_TYPE="$(python3 - <<'PY'
import json, os, pathlib
path = pathlib.Path(os.environ["FIRST_RELEASE_METADATA_PATH"]).parent / "deliver_options.json"
print(json.loads(path.read_text()).get("release_type", ""))
PY
)"
export FIRST_RELEASE_RELEASE_TYPE
log_info "Способ релиза: ${FIRST_RELEASE_RELEASE_TYPE:-manual}"
run_fastlane first_release
fi

# 4. Скриншоты — через прямой ASC API (поддерживает iPhone Duo и все новые диагонали).
# Скриншоты в сторе уже есть — второй раз не заливаем при protect-режиме.
SKIP_SHOTS="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['skip_screenshots'])" "$PLAN_PATH")"

SCREENSHOTS_PATH=""
if [[ "$SKIP_SHOTS" == "True" ]]; then
  log_step "Шаг 4/6: скриншоты пропущены (в сторе уже загружены)"
elif [[ -n "${SCREENSHOTS_ZIP_URL:-}" ]]; then
  log_step "Шаг 4/6: скриншоты"
  # Основной язык приложения: в него уходят кадры, лежащие в корне архива
  # без папки языка (см. default_screenshot_locale в prepare_metadata.py).
  SCREENSHOTS_DEFAULT_LOCALE="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('locale') or '')" "$PLAN_PATH")"
  export SCREENSHOTS_DEFAULT_LOCALE
  python3 - <<'PY'
import sys, os
sys.path.insert(0, os.path.join(os.environ["SCRIPT_DIR"]))
from prepare_metadata import prepare_screenshots, PREPARED_SCREENSHOTS_DIR
prepare_screenshots()
print(f"Скриншоты разложены в {PREPARED_SCREENSHOTS_DIR}")
PY
  SCREENSHOTS_PATH="$PREPARED_DIR/screenshots"
  ORDER_MANIFEST="$PREPARED_DIR/first_release_order_manifest.jsonl"
  rm -f "$ORDER_MANIFEST"
  UPLOADED_SHOT_LOCALES=0
  for locale_dir in "$SCREENSHOTS_PATH"/*; do
    [[ -d "$locale_dir" ]] || continue
    loc="$(basename "$locale_dir")"
    python3 "$SCRIPT_DIR/upload_screenshots_api.py" \
      --locale "$loc" \
      --screenshots-path "$SCREENSHOTS_PATH" \
      --order-manifest "$ORDER_MANIFEST"
    UPLOADED_SHOT_LOCALES=$((UPLOADED_SHOT_LOCALES + 1))
  done
  if [[ "$UPLOADED_SHOT_LOCALES" -eq 0 ]]; then
    log_error "В архиве скриншотов не найдено ни одной папки языка (en-US, de-DE…)."
    exit 1
  fi
  if [[ -f "$ORDER_MANIFEST" ]]; then
    python3 "$SCRIPT_DIR/upload_screenshots_api.py" --finalize "$ORDER_MANIFEST"
  fi
else
  log_step "Шаг 4/6: скриншоты пропущены (SCREENSHOTS_ZIP_URL не задан)"
fi

# 5. То, чего в deliver нет. Каждое поле после записи читается обратно.
log_step "Шаг 5/6: цена, страны, рейтинг, права, IDFA"
# Неудача одного поля здесь не должна отменять подписки. Без телефона не
# встанет информация для ревью — это ожидаемо, — но с set -e скрипт на этом
# обрывался, и шаг 6 не запускался вовсе: подписки не заводились ни у кого,
# у кого не хватало хотя бы одного поля. Код запоминаем, падаем в конце.
STEP5_STATUS=0
python3 "$SCRIPT_DIR/first_release/setup_app.py" --listing "$LISTING_PATH" || STEP5_STATUS=$?

# 6. Подписки. Идут последними: доступность продукта берётся из стран
#    приложения, а их проставляет предыдущий шаг.
log_step "Шаг 6/6: подписки"
PLAN_LOCALE="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('locale') or '')" "$PLAN_PATH")"
LOCALE_ARGS=()
if [[ -n "$PLAN_LOCALE" ]]; then
  LOCALE_ARGS=(--locale "$PLAN_LOCALE")
fi
SUBSCRIPTION_SHOTS=""
if [[ -n "${SUBSCRIPTION_SCREENSHOTS_ZIP_URL:-}" ]]; then
  SUBSCRIPTION_SHOTS="$(python3 "$SCRIPT_DIR/first_release/prepare_subscription_shots.py" \
    "$SUBSCRIPTION_SCREENSHOTS_ZIP_URL" >&2 && echo "$PREPARED_DIR/subscription-screenshots")"
fi
if [[ -n "$SUBSCRIPTION_SHOTS" ]]; then
  python3 "$SCRIPT_DIR/first_release/setup_subscriptions.py" \
    --listing "$LISTING_PATH" --screenshots "$SUBSCRIPTION_SHOTS" "${LOCALE_ARGS[@]}"
else
  python3 "$SCRIPT_DIR/first_release/setup_subscriptions.py" --listing "$LISTING_PATH" "${LOCALE_ARGS[@]}"
fi

if [[ "$STEP5_STATUS" -ne 0 ]]; then
  log_warn "Шаг 5 встал не целиком — подробности выше, в строках «НЕТ»."
  log_warn "Подписки при этом обработаны: шаг 6 выполнен."
  exit "$STEP5_STATUS"
fi

log_info "Первая заливка завершена. Карточка заполнена, на ревью не отправлена."
log_info "Снимок состояния до заливки: $SNAPSHOT_PATH"
