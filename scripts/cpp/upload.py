#!/usr/bin/env python3
"""Создание / обновление Custom Product Page (CPP) и заливка скриншотов через ASC API."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import zipfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent))
sys.path.insert(0, str(SCRIPT_DIR.parent / "lib"))

import pages as cpp_pages  # noqa: E402
from metaclean import strip_metadata  # noqa: E402
from paths import PREPARED_DIR  # noqa: E402
from prepare_metadata import download_google_drive_file  # noqa: E402
from store_locales import store_locale  # noqa: E402
from upload_screenshots_api import (  # noqa: E402
    CPP_PARENT,
    AppStoreConnectClient,
    AppStoreConnectError,
    PROCESSING_TIMEOUT,
    display_type_for_image,
    env_int,
    find_app,
    image_sort_key,
    list_screenshot_sets,
    replace_screenshot_set,
    require_env,
    upload_set,
)

IMAGES = {".png", ".jpg", ".jpeg"}


def spread_zip(archive_path: Path, target: Path, default_locale: str | None = None) -> dict[str, list[Path]]:
    """Раскладывает скриншоты из ZIP по локалям.

    Поддерживает иерархию язык → устройство → скрины (en-US/iPhone/01.png,
    en-US/iPhone Duo/01.png, en-US/iPad/01.png) и плоские папки языков (en-US/01.png).
    Кадры в корне архива уходят в основной язык, если папок языков нет вовсе —
    как в A/B. Всё, что в итоге пропущено, пишем в лог, а не теряем молча.
    """
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)

    by_locale: dict[str, list[Path]] = {}
    per_locale_idx: dict[str, int] = {}
    skipped: list[zipfile.ZipInfo] = []

    def place(member: zipfile.ZipInfo, locale: str, archive: zipfile.ZipFile) -> None:
        per_locale_idx[locale] = per_locale_idx.get(locale, 0) + 1
        out_dir = target / locale
        out_dir.mkdir(exist_ok=True)
        out_file = out_dir / f"{per_locale_idx[locale]:02d}_{Path(member.filename).name}"
        out_file.write_bytes(archive.read(member))
        by_locale.setdefault(locale, []).append(out_file)

    with zipfile.ZipFile(archive_path) as archive:
        members = [
            m for m in archive.infolist()
            if not m.is_dir()
            and "__MACOSX" not in m.filename
            and not Path(m.filename).name.startswith(".")
            and Path(m.filename).suffix.lower() in IMAGES
        ]
        members.sort(key=lambda m: (str(Path(m.filename).parent).lower(), image_sort_key(Path(m.filename))))
        for member in members:
            path = Path(member.filename)
            locale = next(
                (store_locale(part) for part in path.parts[:-1] if store_locale(part)),
                None,
            )
            if not locale:
                skipped.append(member)
                continue
            place(member, locale, archive)

        roots = [m for m in skipped if len(Path(m.filename).parts) == 1]
        if not by_locale and default_locale and roots:
            for member in roots:
                place(member, default_locale, archive)
            skipped = [m for m in skipped if m not in roots]
            print(f"  кадры из корня архива ({len(roots)}) — в основной язык {default_locale}")

    if skipped:
        sample = ", ".join(m.filename for m in skipped[:5])
        print(f"  пропущено кадров вне папок языков: {len(skipped)} ({sample}{'…' if len(skipped) > 5 else ''})")

    for loc in by_locale:
        by_locale[loc].sort(key=image_sort_key)
    return by_locale


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    page_info = plan.get("page") or {}
    page_id = str(page_info.get("id") or "").strip()
    page_name = str(page_info.get("name") or "").strip()
    deep_link = str(page_info.get("deep_link") or "").strip()
    promo_text = str(plan.get("promo_text") or "").strip()
    promo_locale_hint = str(plan.get("promo_locale") or "").strip()
    # Явная просьба очистить промо-текст (поле в форме стёрли до пустого).
    promo_clear = bool(plan.get("promo_clear")) and not promo_text
    zip_url = str(plan.get("zip_url") or "").strip()

    if not page_id and not page_name:
        print("ERROR: не задано название новой CPP-страницы.", file=sys.stderr)
        return 1

    client = AppStoreConnectClient(
        key_id=require_env("ASC_KEY_ID"),
        issuer_id=require_env("ASC_ISSUER_ID"),
        key_path=Path(require_env("ASC_KEY_PATH")),
    )
    app = find_app(client, require_env("APP_IDENTIFIER"))
    primary_locale = cpp_pages.app_primary_locale(client, app["id"])
    # Промо-текст — одна строка в форме, поэтому пишем его только в ту локаль, чей текст
    # редактировали (или в основной язык), а не во все языки архива.
    promo_locale = promo_locale_hint or primary_locale

    version_id = ""
    if not page_id:
        print(f"Создаём новую CPP «{page_name}» (базовая локаль: {primary_locale})...")
        created = cpp_pages.create_page(
            client,
            app["id"],
            name=page_name,
            locale=primary_locale,
            deep_link=deep_link,
            promo_text=promo_text,
        )
        page_id = created["id"]
        version_id = created["version_id"]
        print(f"Создана CPP id={page_id}, version={version_id}, url={created.get('url') or '—'}")
    else:
        existing_pages = cpp_pages.list_pages(client, app["id"])
        match = next((p for p in existing_pages if p["id"] == page_id), None)
        if not match:
            print(f"ERROR: CPP с id={page_id} не найдена в App Store Connect.", file=sys.stderr)
            return 1
        editable = next(
            (v for v in match["versions"] if v["state"] in cpp_pages.EDITABLE_STATES),
            None,
        )
        if editable:
            version_id = editable["id"]
            print(f"Обновляем редактируемую версию {version_id} ({editable['state']}) CPP «{match['name']}»")
            if "deep_link" in page_info and deep_link != (editable.get("deepLink") or ""):
                cpp_pages.update_version(client, version_id, deep_link=deep_link)
        else:
            print(f"Создаём новую версию для CPP «{match['name']}»...")
            version_id = cpp_pages.create_version(client, page_id, deep_link=deep_link)
            print(f"Создана версия CPP id={version_id}")

    if not zip_url:
        if promo_text:
            cpp_pages.ensure_localization(client, version_id, promo_locale, promo_text=promo_text)
            print(f"Промо-текст обновлён для {promo_locale}.")
        elif promo_clear:
            cpp_pages.ensure_localization(client, version_id, promo_locale, clear_promo=True)
            print(f"Промо-текст очищен для {promo_locale}.")
        return 0

    work_dir = PREPARED_DIR / "cpp-upload"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    raw_zip = work_dir / "raw.zip"
    print("Скачиваем ZIP со скриншотами CPP...")
    download_google_drive_file(zip_url, raw_zip)
    print("Очищаем метаданные скриншотов (metaclean)...")
    strip_metadata(raw_zip, "CPP screenshots ZIP")

    by_locale = spread_zip(raw_zip, work_dir / "unpacked", default_locale=primary_locale)
    if not by_locale:
        print("ERROR: в архиве не найдено папок с кодами языков (en-US, de-DE…).", file=sys.stderr)
        return 1

    # Проверяем лимит 10 кадров на диагональ по всем локалям заранее, чтобы не залить половину архива.
    grouped_by_locale: dict[str, dict[str, list[Path]]] = {}
    for locale, files in sorted(by_locale.items()):
        groups: dict[str, list[Path]] = {}
        for img in files:
            dt = display_type_for_image(img)
            groups.setdefault(dt, []).append(img)
        for display_type, imgs in sorted(groups.items()):
            if len(imgs) > 10:
                raise AppStoreConnectError(
                    f"Слишком много скриншотов для {locale} / {display_type}: {len(imgs)} (макс. 10)."
                )
        grouped_by_locale[locale] = groups

    timeout = env_int("SCREENSHOT_API_PROCESSING_TIMEOUT", PROCESSING_TIMEOUT)
    for locale, groups in sorted(grouped_by_locale.items()):
        loc_id = cpp_pages.ensure_localization(
            client,
            version_id,
            locale,
            promo_text=promo_text if promo_text and locale == promo_locale else None,
            clear_promo=promo_clear and locale == promo_locale,
        )
        existing_sets = {
            (s.get("attributes") or {}).get("screenshotDisplayType"): s["id"]
            for s in list_screenshot_sets(client, loc_id, parent=CPP_PARENT)
        }
        for display_type, imgs in sorted(groups.items()):
            if display_type in existing_sets and not args.overwrite:
                print(f"  {locale} / {display_type}: уже есть, пропущено (overwrite=false)")
                continue
            set_id = replace_screenshot_set(client, loc_id, display_type, dry_run=False, parent=CPP_PARENT)
            label = f"CPP {locale} / {display_type}"
            upload_set(client, set_id, imgs, timeout, dry_run=False, label=label, finalize=True)
            print(f"  {label}: загружено {len(imgs)} кадров")

    if promo_text and promo_locale not in grouped_by_locale:
        cpp_pages.ensure_localization(client, version_id, promo_locale, promo_text=promo_text)
        print(f"Промо-текст обновлён для {promo_locale}.")
    elif promo_clear and promo_locale not in grouped_by_locale:
        cpp_pages.ensure_localization(client, version_id, promo_locale, clear_promo=True)
        print(f"Промо-текст очищен для {promo_locale}.")

    print("Заливка CPP завершена.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
