#!/usr/bin/env python3
"""Заводит подписки первого релиза: группу, продукты, цены, скриншоты для ревью.

Обычные прогоны умеют дописывать локализации к продуктам, которые в App Store
Connect уже есть. Здесь продуктов нет вовсе — их надо создать, и порядок
шагов жёсткий, потому что Apple проверяет зависимости, но не объясняет их:

    группа → локализация группы → продукт → локализация продукта
           → ДОСТУПНОСТЬ ПО СТРАНАМ → цены → скриншот для ревью

**Доступность строго до цены.** Без неё POST цены отвечает 409 «An error
occurred while processing the pricing information» и показывает на ценовую
точку, хотя точка правильная. Выяснено перебором на живом приложении: как
только доступность создана, та же самая точка проходит с первого раза.

**Цена нужна на все страны, а не только на базовую.** Продукт остаётся в
MISSING_METADATA, пока цен меньше, чем стран в доступности. Одна цена в USA
даёт 1 из 175 — остальные берутся из equalizations базовой точки, то есть
из пересчёта, который Apple делает сама.

Готовым считается продукт в состоянии READY_TO_SUBMIT. Прогон проверяет это
чтением обратно и падает, если хоть один продукт не дотянул.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent))

from build_metadata import dig, value_of  # noqa: E402
from currency import CurrencyError, currency_of, territory_of as base_territory  # noqa: E402
from setup_app import Problem, read_back, short_error, Step  # noqa: E402
from upload_screenshots_api import (  # noqa: E402
    AppStoreConnectClient,
    AppStoreConnectError,
    find_app,
    require_env,
)

# Длительность словами листинга → enum ASC.
PERIODS = {
    "1 week": "ONE_WEEK",
    "1 month": "ONE_MONTH",
    "2 months": "TWO_MONTHS",
    "3 months": "THREE_MONTHS",
    "6 months": "SIX_MONTHS",
    "1 year": "ONE_YEAR",
}

# Сколько цен ставим за раз. Шесть потоков на CarPlay2 (8 октября 2026)
# выбрали лимит Apple на втором продукте: 429 пачкой, пять повторов
# клиента не помогли, и месячная подписка осталась без цен. Три потока —
# около минуты на продукт, и недобранное добирается вторым, медленным кругом.
PRICE_WORKERS = 3

# Круги добора цен после 429: пауза растёт, потоков нет вовсе.
PRICE_RETRY_ROUNDS = 4
PRICE_RETRY_PAUSE = 20


# Billing Grace Period — настройка всего приложения, не продукта. Значения —
# как команда ставит руками (Артём Прищепов, 8 октября 2026): 28 дней, все
# продления (и после пробного периода, и платные), прод и песочница. Схема —
# SubscriptionGracePeriod в OpenAPI App Store Connect 4.5.1.
GRACE_PERIOD = {
    "optIn": True,
    "sandboxOptIn": True,
    "duration": "TWENTY_EIGHT_DAYS",
    "renewalType": "ALL_RENEWALS",
}

# Длительность пробного периода → SubscriptionOfferDuration.
TRIAL_PERIODS = {
    "3 days": "THREE_DAYS",
    "1 week": "ONE_WEEK", "7 days": "ONE_WEEK",
    "2 weeks": "TWO_WEEKS", "14 days": "TWO_WEEKS",
    "1 month": "ONE_MONTH",
    "2 months": "TWO_MONTHS",
    "3 months": "THREE_MONTHS",
    "6 months": "SIX_MONTHS",
    "1 year": "ONE_YEAR",
}
ISO_TRIALS = {"P3D": "THREE_DAYS", "P1W": "ONE_WEEK", "P7D": "ONE_WEEK",
              "P2W": "TWO_WEEKS", "P14D": "TWO_WEEKS", "P1M": "ONE_MONTH",
              "P2M": "TWO_MONTHS", "P3M": "THREE_MONTHS", "P6M": "SIX_MONTHS",
              "P1Y": "ONE_YEAR"}

# Состояния продукта, в которых он уже отдан Apple: дальше его ведёт ревью.
REVIEWED_STATES = {"WAITING_FOR_REVIEW", "IN_REVIEW", "APPROVED"}


def trial_of(text) -> str | None:
    """Пробный период из листинга → enum Apple. None — пробного нет.

    Скилл пишет его словами («3 days free») или как в .storekit («P3D»).
    Заводим только бесплатный пробный: платное вводное предложение
    (pay as you go, pay up front) требует ценовой точки и решения о цене —
    оно остаётся руками, и об этом говорит ошибка.
    """
    if text is None:
        return None
    raw = str(text).strip()
    if not raw or raw.lower() in ("none", "no", "нет", "null"):
        return None
    if raw.upper() in ISO_TRIALS:
        return ISO_TRIALS[raw.upper()]
    key = " ".join(raw.lower().replace("-", " ").split())
    if not re.search(r"free|trial|бесплат|пробн", key) and not re.fullmatch(r"\d+ \w+", key):
        raise Problem(f"вводное предложение «{raw}» не бесплатный пробный период — "
                      "платное заводится руками в App Store Connect")
    for words, enum in TRIAL_PERIODS.items():
        number, unit = words.split()
        if re.search(rf"\b{number}[ -]?{unit.rstrip('s')}s?\b", key):
            return enum
    raise Problem(f"длительность пробного периода «{raw}» не распознана; можно: "
                  + ", ".join(TRIAL_PERIODS))


def trial_fields(item: dict) -> dict:
    """Пробный период продукта. Нераспознанный не отменяет продукт: подписка
    заводится, а пробный период уходит в предупреждение с причиной."""
    try:
        return {"trial": trial_of(value_of(item, "introductory_offer")[0]), "trial_note": None}
    except Problem as error:
        return {"trial": None, "trial_note": str(error)}


def post_all(items: list, send, what: str) -> None:
    """Пачка однотипных POST с добором после 429.

    Сначала в PRICE_WORKERS потоков, затем недобранное — по одному, с
    растущей паузой: лимит Apple минутный. Общий для цен и пробного периода
    по странам — оба упираются в один и тот же лимит.
    """
    def attempt(item) -> object | None:
        try:
            send(item)
            return None
        except AppStoreConnectError as error:
            if "429" not in str(error):
                raise
            return item

    with ThreadPoolExecutor(max_workers=PRICE_WORKERS) as pool:
        left = [item for item in pool.map(attempt, items) if item is not None]

    for round_no in range(1, PRICE_RETRY_ROUNDS + 1):
        if not left:
            break
        pause = PRICE_RETRY_PAUSE * round_no
        print(f"    Apple притормозил запросы: {len(left)} ({what}) добираем "
              f"через {pause} с (круг {round_no}/{PRICE_RETRY_ROUNDS})", flush=True)
        time.sleep(pause)
        left = [item for item in left if attempt(item) is not None]

    if left:
        raise Problem(f"Apple не дал поставить {what} в {len(left)} странах "
                      "(слишком много запросов) — перезапустите заливку позже")


def price_of(text) -> float:
    """Цена числом. Файл листинга пишет её по-разному, Apple ждёт число.

    Встречались «6.99 USD», «$6.99», «6,99» — валюту в листинге указывать
    незачем (цена задаётся ценовой точкой базовой территории), но раз она там
    бывает, разбирать её здесь дешевле, чем терять продукт целиком: без цены
    продукт пропускается и пейволл уезжает в стор пустым.
    """
    cleaned = re.sub(r"[^\d.,-]", "", str(text)).replace(",", ".")
    if not cleaned:
        raise Problem(f"цена «{text}» не похожа на число")
    try:
        return float(cleaned)
    except ValueError as error:
        raise Problem(f"цена «{text}» не похожа на число") from error


def period_of(text: str) -> str:
    key = " ".join(str(text).split()).lower().rstrip(".")
    if key in PERIODS:
        return PERIODS[key]
    # «1 years», «one year» и прочее в файл попадает регулярно.
    for name, enum in PERIODS.items():
        if key.replace("s", "") == name.replace("s", ""):
            return enum
    raise Problem(
        f"длительность «{text}» не совпала ни с одной из: {', '.join(PERIODS)}")


def pick_group(groups: list[dict], name: str, product_ids: list[str]) -> tuple[str | None, str | None]:
    """Какой группой работать: (id группы или None — искать/создавать по имени, заметка).

    groups — [{"id", "name", "products": [product id, …]}] из App Store Connect.
    Если продукты из листинга уже лежат в группе, работаем с ней, а не с именем
    из листинга: иначе заводится пустая группа рядом, а у настоящей так и не
    появляется название для показа — и подписки висят в MISSING_METADATA
    (Pulse 3, 12 октября: продукты в «PRO», листинг звал группу «premium»).
    Продукты в разных группах свести сами не можем — переносить подписки
    между группами API не даёт, это делается в App Store Connect руками.
    """
    where = {pid: g for g in groups for pid in g["products"] if pid in product_ids}
    homes = {g["id"]: g for g in where.values()}
    if len(homes) > 1:
        parts = "; ".join(f"{pid} в «{g['name']}»" for pid, g in where.items())
        raise Problem(f"подписки лежат в разных группах ({parts}). Сведите их в одну группу "
                      "в App Store Connect и запустите заливку снова")
    if homes:
        home = next(iter(homes.values()))
        note = None if home["name"] == name else (
            f"подписки уже в группе «{home['name']}» — работаем с ней; "
            f"имя «{name}» из листинга не применяем, пустую группу не заводим")
        return home["id"], note
    return None, None


class Subscriptions:
    def __init__(self, client: AppStoreConnectClient, app_id: str, listing: dict,
                 locale: str, shots: Path | None) -> None:
        self.client = client
        self.app_id = app_id
        self.listing = listing
        self.locale = locale
        self.shots = shots
        self.gaps: dict[str, dict] = {}
        self.overwrite: bool = False
        self.last_shot_status: str = "skipped"
        # Некритичное, что не встало: grace period, пробный период. Продукт
        # без них всё равно уходит на ревью — это предупреждение, не сбой.
        self.soft: list[str] = []

    def maybe(self, path: str):
        """GET, который отвечает None вместо исключения на 404.

        Клиент репозитория на 404 бросает AppStoreConnectError, а здесь 404 —
        это нормальный ответ «такого ещё нет»: у нового продукта нет ни
        доступности, ни кадра для ревью.
        """
        try:
            return self.client.request("GET", path)
        except AppStoreConnectError as error:
            if " 404:" in str(error) or "with 404" in str(error):
                return None
            raise

    # ── группа ────────────────────────────────────────────────────────────

    def group(self, name: str) -> str:
        """Ищет группу по имени, создаёт если нет. Повторный прогон не плодит."""
        for existing in self.client.get_all(f"/apps/{self.app_id}/subscriptionGroups?limit=50"):
            if existing["attributes"].get("referenceName") == name:
                return existing["id"]

        created = self.client.request("POST", "/subscriptionGroups", json={"data": {
            "type": "subscriptionGroups",
            "attributes": {"referenceName": name},
            "relationships": {"app": {"data": {"type": "apps", "id": self.app_id}}}}})
        return created["data"]["id"]

    def resolve_group(self, name: str, product_ids: list[str]) -> str:
        """Группа, где уже лежат продукты из листинга, а если их нет нигде — по имени."""
        groups = [{"id": g["id"], "name": g["attributes"].get("referenceName"),
                   "products": [s["attributes"].get("productId") for s in self.client.get_all(
                       f"/subscriptionGroups/{g['id']}/subscriptions?limit=100")]}
                  for g in self.client.get_all(f"/apps/{self.app_id}/subscriptionGroups?limit=50")]
        group_id, note = pick_group(groups, name, product_ids)
        if note:
            print(f"  {note}")
            print(f"NOTE: {note}")
        return group_id or self.group(name)

    def group_localization(self, group_id: str, name: str) -> None:
        for existing in self.client.get_all(
                f"/subscriptionGroups/{group_id}/subscriptionGroupLocalizations?limit=50"):
            if existing["attributes"].get("locale") == self.locale:
                return
        self.client.request("POST", "/subscriptionGroupLocalizations", json={"data": {
            "type": "subscriptionGroupLocalizations",
            "attributes": {"name": name, "locale": self.locale},
            "relationships": {"subscriptionGroup": {
                "data": {"type": "subscriptionGroups", "id": group_id}}}}})

    # ── продукт ───────────────────────────────────────────────────────────

    def product(self, group_id: str, product: dict, notes: str | None) -> str:
        product_id = product["product_id"]

        # Ищем по ВСЕМ группам приложения, а не только по целевой: product id
        # уникален в пределах приложения, и продукт мог быть заведён раньше в
        # соседней группе. Найдя, переиспользуем — плодить дубль всё равно
        # не дадут.
        for group in self.client.get_all(f"/apps/{self.app_id}/subscriptionGroups?limit=50"):
            for existing in self.client.get_all(
                    f"/subscriptionGroups/{group['id']}/subscriptions?limit=100"):
                if existing["attributes"].get("productId") == product_id:
                    if group["id"] != group_id:
                        print(f"    продукт уже есть в группе "
                              f"«{group['attributes'].get('referenceName')}» — беру его")
                    return existing["id"]

        attributes = {
            "name": product["display_name"],
            "productId": product_id,
            "subscriptionPeriod": product["period"],
            "familySharable": False,
        }
        if notes:
            attributes["reviewNote"] = notes

        try:
            created = self.client.request("POST", "/subscriptions", json={"data": {
                "type": "subscriptions",
                "attributes": attributes,
                "relationships": {"group": {
                    "data": {"type": "subscriptionGroups", "id": group_id}}}}})
        except AppStoreConnectError as error:
            if "already been used" in str(error):
                # Живой продукт с таким id мы бы нашли выше и обновили. Раз не
                # нашли, а Apple говорит «занят» — продукт был удалён. Через
                # API он не виден нигде (коллекцию подписок ASC не отдаёт
                # вовсе), а идентификатор остаётся занятым навсегда. Проверено.
                raise Problem(
                    f"product id «{product_id}» занят удалённым продуктом. Живой продукт "
                    "прогон нашёл бы и обновил, но удалённый через API не виден, а id "
                    "Apple обратно не отдаёт. Нужен другой id в файле листинга. "
                    "На будущее: продукты подписок не удаляют, а снимают с продажи") from error
            raise
        return created["data"]["id"]

    def localization(self, sub_id: str, product: dict, overwrite: bool = False) -> str:
        for existing in self.client.get_all(
                f"/subscriptions/{sub_id}/subscriptionLocalizations?limit=50"):
            if existing["attributes"].get("locale") == self.locale:
                if not overwrite:
                    return "skipped"
                attrs = existing.get("attributes", {})
                if (attrs.get("name") or "") == product["display_name"] and (
                    attrs.get("description") or ""
                ) == product["description"]:
                    return "unchanged"
                self.client.request(
                    "PATCH",
                    f"/subscriptionLocalizations/{existing['id']}",
                    json={"data": {
                        "type": "subscriptionLocalizations",
                        "id": existing["id"],
                        "attributes": {
                            "name": product["display_name"],
                            "description": product["description"],
                        },
                    }},
                )
                return "updated"
        self.client.request("POST", "/subscriptionLocalizations", json={"data": {
            "type": "subscriptionLocalizations",
            "attributes": {"name": product["display_name"],
                           "description": product["description"],
                           "locale": self.locale},
            "relationships": {"subscription": {
                "data": {"type": "subscriptions", "id": sub_id}}}}})
        return "created"

    # ── доступность: обязательный шаг перед ценой ──────────────────────────

    def availability(self, sub_id: str) -> list[str]:
        """Страны подписки = страны приложения. Возвращает их коды."""
        rows = self.maybe(
            f"https://api.appstoreconnect.apple.com/v2/appAvailabilities/"
            f"{self.app_id}/territoryAvailabilities?limit=200&include=territory") or {}
        codes = [r["relationships"]["territory"]["data"]["id"]
                 for r in rows.get("data", []) if r["attributes"].get("available")]
        if not codes:
            raise Problem("у приложения нет ни одной страны — сначала цена и страны приложения")

        if self.maybe(f"/subscriptions/{sub_id}/subscriptionAvailability"):
            return codes

        self.client.request("POST", "/subscriptionAvailabilities", json={"data": {
            "type": "subscriptionAvailabilities",
            "attributes": {"availableInNewTerritories": True},
            "relationships": {
                "subscription": {"data": {"type": "subscriptions", "id": sub_id}},
                "availableTerritories": {
                    "data": [{"type": "territories", "id": code} for code in codes]},
            }}})
        return codes

    # ── цены ──────────────────────────────────────────────────────────────

    def price_points(self, sub_id: str, price: float, currency: str = "USD") -> list[str]:
        """Базовая точка в стране валюты плюс её пересчёт на остальные страны."""
        base_country = base_territory(currency)
        points = self.client.get_all(
            f"/subscriptions/{sub_id}/pricePoints?filter[territory]={base_country}&limit=200")
        base = None
        for point in points:
            if abs(float(point["attributes"]["customerPrice"]) - price) < 0.0001:
                base = point
                break
        if base is None:
            near = sorted({float(p["attributes"]["customerPrice"]) for p in points},
                          key=lambda x: abs(x - price))[:6]
            raise Problem(f"нет ценовой точки {price} {currency}; ближайшие: {sorted(near)}")

        equalized = self.client.get_all(
            f"/subscriptionPricePoints/{base['id']}/equalizations?limit=200")
        return [base["id"]] + [p["id"] for p in equalized]

    def set_prices(self, sub_id: str, price: float, currency: str = "USD") -> int:
        prices_path = f"/subscriptions/{sub_id}/prices?limit=200&include=territory"
        if hasattr(self.client, "get_all"):
            rows = self.client.get_all(prices_path)
        else:
            rows = []
            next_path: str | None = prices_path
            while next_path:
                resp = self.client.request("GET", next_path)
                rows.extend(resp.get("data", []))
                next_path = resp.get("links", {}).get("next")
        have_by_territory = {
            row["relationships"]["territory"]["data"]["id"]: (
                ((row.get("relationships") or {}).get("subscriptionPricePoint") or {}).get("data") or {}
            ).get("id")
            for row in rows
        }
        have = set(have_by_territory)
        wanted = self.price_points(sub_id, price, currency)
        if have and len(have) >= len(wanted):
            base_country = base_territory(currency)
            existing_base_point = have_by_territory.get(base_country)
            if existing_base_point and wanted and existing_base_point != wanted[0]:
                print(
                    f"    ПРЕДУПРЕЖДЕНИЕ: у подписки уже задана сетка цен ({base_country}), "
                    "новая цена в сторе не перезаписана — смените тарифную сетку в App Store Connect.",
                    file=sys.stderr,
                )
            return len(have)

        def put(point_id: str) -> None:
            self.client.request("POST", "/subscriptionPrices", json={"data": {
                "type": "subscriptionPrices",
                "attributes": {"startDate": None, "preserveCurrentPrice": False},
                "relationships": {
                    "subscription": {"data": {"type": "subscriptions", "id": sub_id}},
                    "subscriptionPricePoint": {
                        "data": {"type": "subscriptionPricePoints", "id": point_id}},
                }}})

        # Территории, где цена уже есть, ASC второй раз не принимает, поэтому
        # ставим только недостающие — иначе повторный прогон падает пачкой 409.
        todo = [pid for pid in wanted if territory_of(pid) not in have]

        post_all(todo, put, "цены")
        return len(have) + len(todo)

    # ── скриншот для ревью ────────────────────────────────────────────────

    def screenshot(self, sub_id: str, product_id: str, overwrite: bool = False) -> bool:
        if self.shots is None:
            existing = self.maybe(f"/subscriptions/{sub_id}/appStoreReviewScreenshot")
            has_existing = bool(existing and existing.get("data"))
            self.last_shot_status = "exists" if has_existing else "skipped"
            return has_existing

        # Сначала находим замену на диске, и только потом удаляем старый кадр у Apple,
        # чтобы ошибка с архивом не оставила подписку в MISSING_METADATA без скриншота.
        found = [p for p in sorted(self.shots.iterdir())
                 if p.is_file() and p.stem == product_id]
        if not found:
            raise Problem(
                f"в архиве подписок нет кадра для «{product_id}» — имя файла должно "
                f"быть ровно product id, нашлось: {[p.name for p in self.shots.iterdir()]}")

        existing = self.maybe(f"/subscriptions/{sub_id}/appStoreReviewScreenshot")
        if existing and existing.get("data"):
            if not overwrite:
                self.last_shot_status = "exists"
                return True
            old_id = existing["data"]["id"]
            self.client.request("DELETE", f"/subscriptionAppStoreReviewScreenshots/{old_id}")

        image = found[0]
        data = image.read_bytes()
        reserved = self.client.request(
            "POST", "/subscriptionAppStoreReviewScreenshots", json={"data": {
                "type": "subscriptionAppStoreReviewScreenshots",
                "attributes": {"fileName": image.name, "fileSize": len(data)},
                "relationships": {"subscription": {
                    "data": {"type": "subscriptions", "id": sub_id}}}}})
        shot_id = reserved["data"]["id"]
        for operation in reserved["data"]["attributes"]["uploadOperations"]:
            self.client.upload_operation(operation, image)
        self.client.request(
            "PATCH", f"/subscriptionAppStoreReviewScreenshots/{shot_id}", json={"data": {
                "type": "subscriptionAppStoreReviewScreenshots", "id": shot_id,
                "attributes": {"uploaded": True,
                               "sourceFileChecksum": hashlib.md5(data).hexdigest()}}})
        self.last_shot_status = "uploaded"
        return True

    # ── один продукт целиком ──────────────────────────────────────────────

    # ── пробный период и grace period ─────────────────────────────────────

    def trial(self, sub_id: str, duration: str, codes: list[str]) -> str:
        """Бесплатный пробный период продукта. Уже есть — не трогаем.

        Страна в схеме Apple необязательна: сначала пробуем одним вызовом на
        все страны. Если Apple потребует страну — заводим по каждой, где
        продукт продаётся, тем же медленным порядком, что и цены.
        """
        existing = self.client.get_all(f"/subscriptions/{sub_id}/introductoryOffers?limit=200")
        if existing:
            return f"уже есть ({len(existing)})"

        def body(territory: str | None = None) -> dict:
            relationships = {"subscription": {"data": {"type": "subscriptions", "id": sub_id}}}
            if territory:
                relationships["territory"] = {"data": {"type": "territories", "id": territory}}
            return {"data": {
                "type": "subscriptionIntroductoryOffers",
                "attributes": {"duration": duration, "offerMode": "FREE_TRIAL",
                               "numberOfPeriods": 1, "startDate": None, "endDate": None},
                "relationships": relationships,
            }}

        try:
            self.client.request("POST", "/subscriptionIntroductoryOffers", json=body())
            return "заведён на все страны"
        except AppStoreConnectError as error:
            if "territor" not in str(error).lower():
                raise
        post_all(codes, lambda code: self.client.request(
            "POST", "/subscriptionIntroductoryOffers", json=body(code)), "пробный период")
        return f"заведён в {len(codes)} странах"

    def grace_period(self) -> str:
        """Billing Grace Period приложения — по значениям команды."""
        payload = self.client.request("GET", f"/apps/{self.app_id}/subscriptionGracePeriod")
        current = payload["data"]
        if all(current.get("attributes", {}).get(k) == v for k, v in GRACE_PERIOD.items()):
            return "уже включён"
        self.client.request("PATCH", f"/subscriptionGracePeriods/{current['id']}", json={
            "data": {"type": "subscriptionGracePeriods", "id": current["id"],
                     "attributes": GRACE_PERIOD}})
        return "включён: 28 дней, все продления, прод и песочница"

    def apply(self, group_id: str, product: dict, notes: str | None, overwrite: bool = False) -> str:
        effective_overwrite = overwrite or getattr(self, "overwrite", False)
        sub_id = self.product(group_id, product, notes)
        self.localization(sub_id, product, overwrite=effective_overwrite)
        codes = self.availability(sub_id)
        placed = self.set_prices(sub_id, product["price"], product.get("currency", "USD"))
        shot = self.screenshot(sub_id, product["product_id"], overwrite=effective_overwrite)
        print(f"    страны: {len(codes)}, цены: {placed}, кадр для ревью: "
              f"{'есть' if shot else 'НЕТ'}")
        if product.get("trial_note"):
            print(f"  ПРЕДУПРЕЖДЕНИЕ пробный период {product['product_id']}: "
                  f"не залилось — {product['trial_note']}", file=sys.stderr)
            self.soft.append(f"пробный период {product['product_id']}")
        if product.get("trial"):
            # Пробный период не держит продукт: без него подписка всё равно
            # уходит на ревью, поэтому сбой здесь — предупреждение.
            try:
                print(f"    пробный период: {self.trial(sub_id, product['trial'], codes)}")
            except (Problem, AppStoreConnectError) as error:
                print(f"  ПРЕДУПРЕЖДЕНИЕ пробный период {product['product_id']}: "
                      f"не залилось — {short_error(error)}", file=sys.stderr)
                self.soft.append(f"пробный период {product['product_id']}")
        # Запоминаем, чего не хватило: если продукт застрянет в
        # MISSING_METADATA только из-за кадра, это не сбой, а пробел в данных.
        self.gaps[sub_id] = {
            "prices_short": placed < len(codes),
            "no_screenshot": not shot,
        }
        return sub_id

    def state(self, sub_id: str) -> str:
        payload = self.client.request(
            "GET", f"/subscriptions/{sub_id}?fields[subscriptions]=state")
        return payload["data"]["attributes"].get("state", "?")


def territory_of(price_point_id: str) -> str:
    """Код страны из идентификатора ценовой точки."""
    import base64
    import json as _json

    padded = price_point_id + "=" * (-len(price_point_id) % 4)
    return _json.loads(base64.urlsafe_b64decode(padded))["t"]


def products_from(listing: dict) -> tuple[list[dict], list[str]]:
    """Продукты, которые можно заводить, и причины по тем, которые нельзя.

    Продукт заводится только целиком: без цены или без описания он застрянет
    в MISSING_METADATA и всё равно не уйдёт на ревью. Поэтому неполный
    продукт пропускается целиком, а остальные заводятся — одна незакрытая
    строка не должна отменять весь пейволл.
    """
    raw = dig(listing, "subscriptions.products")
    if not isinstance(raw, list) or not raw:
        return [], ["subscriptions.products: нет ни одного продукта"]

    out, skipped = [], []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            skipped.append(f"продукт №{index}: ожидается блок полей")
            continue

        name = value_of(item, "id")[0] or f"№{index}"
        missing = []

        def take(key: str):
            text, why = value_of(item, key)
            if text is None:
                missing.append(f"{key} ({why})")
            return text

        values = {key: take(key) for key in ("id", "display_name", "description", "price")}
        duration = item.get("duration") or take("duration")

        if missing:
            skipped.append(f"продукт {name}: не заполнено — {', '.join(missing)}")
            continue

        try:
            price = price_of(values["price"])
            currency = currency_of(values["price"], value_of(item, "currency")[0])
            period = period_of(duration)
        except (ValueError, Problem, CurrencyError) as error:
            skipped.append(f"продукт {name}: {error}")
            continue

        out.append({
            "product_id": values["id"],
            "display_name": values["display_name"],
            "description": values["description"],
            "period": period,
            "price": price,
            "currency": currency,
            **trial_fields(item),
        })
    return out, skipped


def text_updates_from(listing: dict) -> tuple[list[dict], list[str]]:
    """Обновления только текстов существующих подписок (без цены и длительности)."""
    raw = dig(listing, "subscriptions.products")
    if not isinstance(raw, list) or not raw:
        return [], ["subscriptions.products: нет ни одного продукта"]

    out, skipped = [], []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            skipped.append(f"продукт №{index}: ожидается блок полей")
            continue

        name = value_of(item, "id")[0] or f"№{index}"
        missing = []

        def take(key: str):
            text, why = value_of(item, key)
            if text is None:
                missing.append(f"{key} ({why})")
            return text

        values = {key: take(key) for key in ("id", "display_name", "description")}
        if missing:
            skipped.append(f"продукт {name}: не заполнено — {', '.join(missing)}")
            continue

        display_name = values["display_name"].strip()
        description = values["description"].strip()
        if len(display_name) > 30:
            skipped.append(f"продукт {name}: отображаемое имя длиннее 30 знаков ({len(display_name)})")
            continue
        if len(description) > 45:
            skipped.append(f"продукт {name}: описание длиннее 45 знаков ({len(description)})")
            continue

        out.append({
            "product_id": values["id"].strip(),
            "display_name": display_name,
            "description": description,
        })
    return out, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listing", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path,
                        help="папка с кадрами для ревью: имя файла = product id")
    parser.add_argument("--locale", default="",
                        help="явная локаль подписок (по умолчанию meta.locale)")
    parser.add_argument("--verify", action="store_true", help="только прочитать состояние")
    args = parser.parse_args()

    listing = yaml.safe_load(args.listing.read_text(encoding="utf-8"))
    if not isinstance(listing, dict):
        print(f"ERROR: {args.listing} — не похоже на листинг App Store", file=sys.stderr)
        return 1

    shots = args.screenshots if args.screenshots and args.screenshots.is_dir() else None
    overwrite = os.environ.get("FIRST_RELEASE_OVERWRITE", "").strip().lower() in (
        "yes", "true", "1")
    sub_locale = str(dig(listing, "subscriptions.locale") or "").strip()
    locale = sub_locale or args.locale.strip() or str(dig(listing, "meta.locale") or "en-US")

    if dig(listing, "subscriptions") is not None and bool(dig(listing, "subscriptions.update_only")):
        items, skipped = text_updates_from(listing)
        if skipped:
            print(f"Пропущено продуктов: {len(skipped)}")
            for line in skipped:
                print(f"  - {line}")
        if not items:
            print("ERROR: нет ни одной подписки для обновления текстов.", file=sys.stderr)
            return 1

        client = AppStoreConnectClient(
            key_id=require_env("ASC_KEY_ID"),
            issuer_id=require_env("ASC_ISSUER_ID"),
            key_path=Path(require_env("ASC_KEY_PATH")),
        )
        app = find_app(client, require_env("APP_IDENTIFIER"))
        setup = Subscriptions(client, app["id"], listing, locale, shots)
        setup.overwrite = overwrite
        groups = client.get_all(f"/apps/{app['id']}/subscriptionGroups?limit=200")
        by_product_id: dict[str, str] = {}
        for grp in groups:
            subs = client.get_all(f"/subscriptionGroups/{grp['id']}/subscriptions?limit=100")
            for sub in subs:
                pid = str(sub.get("attributes", {}).get("productId") or "").strip()
                if pid:
                    by_product_id[pid] = sub["id"]

        missing_ids = [item["product_id"] for item in items if item["product_id"] not in by_product_id]
        if missing_ids:
            print(
                f"ERROR: подписки не найдены в App Store Connect: {', '.join(missing_ids)}. "
                f"Доступные product id: {', '.join(sorted(by_product_id)) or 'нет'}",
                file=sys.stderr,
            )
            return 1

        images_by_stem = (
            {
                p.stem: p
                for p in sorted(shots.iterdir())
                if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg"}
            }
            if shots
            else {}
        )
        wanted_ids = {item["product_id"] for item in items}
        extra_images = [p.name for stem, p in images_by_stem.items() if stem not in wanted_ids]
        if extra_images:
            print(
                f"  ПРЕДУПРЕЖДЕНИЕ: лишние файлы в архиве подписок не совпали с выбранными product id: {', '.join(extra_images)}",
                file=sys.stderr,
            )

        failed_items: list[str] = []
        for item in items:
            pid = item["product_id"]
            sub_id = by_product_id[pid]
            if not args.verify:
                try:
                    loc_status = setup.localization(sub_id, item, overwrite=overwrite)
                    status_label = {
                        "created": "добавлены",
                        "updated": "обновлены",
                        "unchanged": "без изменений",
                        "skipped": "пропущены (уже заполнены, перезапись выключена)",
                    }.get(loc_status, loc_status)
                    print(f"  тексты подписки {pid} ({locale}): {status_label}")
                    if pid in images_by_stem:
                        setup.screenshot(sub_id, pid, overwrite=overwrite)
                        shot_label = (
                            "загружен"
                            if setup.last_shot_status == "uploaded"
                            else "пропущен (уже есть в сторе, перезапись выключена)"
                        )
                        print(f"  кадр для ревью {pid}: {shot_label}")
                except (Problem, AppStoreConnectError) as error:
                    print(f"  НЕТ подписка {pid}: {short_error(error)}", file=sys.stderr)
                    failed_items.append(pid)
        if failed_items:
            print(f"ERROR: не удалось обновить подписки: {', '.join(failed_items)}", file=sys.stderr)
            return 1
        print(f"Локализации подписок обработаны: {len(items)} шт.")
        return 0

    if dig(listing, "subscriptions") is None:
        if shots is None:
            print("Подписок в листинге нет — шаг пропущен.")
            return 0
        images = [p for p in sorted(shots.iterdir())
                  if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg"}]
        if not images:
            print("В архиве подписок нет изображений — шаг пропущен.")
            return 0
        client = AppStoreConnectClient(
            key_id=require_env("ASC_KEY_ID"),
            issuer_id=require_env("ASC_ISSUER_ID"),
            key_path=Path(require_env("ASC_KEY_PATH")),
        )
        app = find_app(client, require_env("APP_IDENTIFIER"))
        setup = Subscriptions(client, app["id"], listing, locale, shots)
        setup.overwrite = overwrite
        groups = client.get_all(f"/apps/{app['id']}/subscriptionGroups?limit=200")
        by_product_id: dict[str, str] = {}
        for grp in groups:
            subs = client.get_all(f"/subscriptionGroups/{grp['id']}/subscriptions?limit=100")
            for sub in subs:
                pid = str(sub.get("attributes", {}).get("productId") or "").strip()
                if pid:
                    by_product_id[pid] = sub["id"]
        missing = [img.name for img in images if img.stem not in by_product_id]
        if missing:
            print(
                f"ERROR: кадры подписок не совпали с product id в App Store Connect: "
                f"{', '.join(missing)}. Найдены подписки: {', '.join(sorted(by_product_id)) or 'нет'}",
                file=sys.stderr,
            )
            return 1
        failed_shots: list[str] = []
        for img in images:
            pid = img.stem
            try:
                setup.screenshot(by_product_id[pid], pid, overwrite=overwrite)
                shot_label = (
                    "загружен"
                    if setup.last_shot_status == "uploaded"
                    else "пропущен (уже есть в сторе, перезапись выключена)"
                )
                print(f"  кадр для ревью {pid}: {shot_label} ({img.name})")
            except (Problem, AppStoreConnectError) as error:
                print(f"  НЕТ кадр для ревью {pid}: {short_error(error)}", file=sys.stderr)
                failed_shots.append(pid)
        if failed_shots:
            print(f"ERROR: не удалось загрузить кадры подписок: {', '.join(failed_shots)}", file=sys.stderr)
            return 1
        print(f"Кадры подписок обработаны: {len(images)} шт.")
        return 0

    client = AppStoreConnectClient(
        key_id=require_env("ASC_KEY_ID"),
        issuer_id=require_env("ASC_ISSUER_ID"),
        key_path=Path(require_env("ASC_KEY_PATH")),
    )
    app = find_app(client, require_env("APP_IDENTIFIER"))

    setup = Subscriptions(client, app["id"], listing, locale, shots)
    setup.overwrite = overwrite

    group_name, why = value_of(listing, "subscriptions.group")
    if group_name is None:
        print(f"Группа подписок не закрыта ({why}) — продукты не заводим.")
        return 0
    notes, _ = value_of(listing, "subscriptions.notes")
    products, skipped = products_from(listing)

    if skipped:
        print(f"Пропущено продуктов: {len(skipped)}")
        for line in skipped:
            print(f"  - {line}")
    if not products:
        print("Заводить нечего — ни один продукт не закрыт полностью.")
        return 0

    failures, warnings = [], []
    try:
        group_id = setup.resolve_group(group_name, [p["product_id"] for p in products])
        # Название для показа дописываем той группе, где продукты, если его нет
        # для языка листинга. Уже заполненное не трогаем.
        setup.group_localization(group_id, group_name)
        print(f"  группа «{group_name}»: {group_id}")
        if not args.verify:
            try:
                print(f"  grace period: {setup.grace_period()}")
            except (Problem, AppStoreConnectError) as error:
                print(f"  ПРЕДУПРЕЖДЕНИЕ grace period: не залилось — {short_error(error)}",
                      file=sys.stderr)
                setup.soft.append("grace period")

        for product in products:
            print(f"  продукт {product['product_id']} ({product['period']}, "
                  f"{product['price']} {product.get('currency', 'USD')})")
            try:
                sub_id = (setup.apply(group_id, product, notes) if not args.verify
                          else find_subscription(setup, group_id, product["product_id"]))
            except (Problem, AppStoreConnectError) as error:
                # Один сломанный продукт не отменяет остальные: у каждого свой
                # id, своя цена и свой кадр — общего у них только группа.
                print(f"    НЕ ЗАВЕДЁН: {error}", file=sys.stderr)
                print(f"ПРИЧИНА подписка {product['product_id']}: {short_error(error)}",
                      file=sys.stderr)
                failures.append(f"{product['product_id']}: {str(error)[:80]}")
                continue
            # Продукт уже прошёл ревью или стоит в очереди — отправлять его
            # заново не нужно, и ждать READY_TO_SUBMIT бессмысленно: в это
            # состояние он больше не вернётся (Dog Translator 1, 20 октября).
            now = setup.state(sub_id)
            if now in REVIEWED_STATES:
                print(f"    состояние: {now} — уже на ревью или одобрен, отправлять не нужно")
                continue
            step = Step(product["product_id"], "READY_TO_SUBMIT",
                        lambda _want: None, lambda: setup.state(sub_id))
            # Кадр для ревью Apple обрабатывает не сразу, а пока не обработает,
            # статус MISSING_METADATA. Ждём до двух минут, прежде чем звать это сбоем.
            got, ok = read_back(step, attempts=1 if args.verify else 24, delay=5.0)
            print(f"    состояние: {got}")
            if not ok:
                gap = setup.gaps.get(sub_id, {})
                # Решение владельца: заливаем, что есть, а пробел в данных —
                # предупреждение, а не красный прогон. Продукт заведён целиком,
                # кроме кадра для ревью, а кадр не передан вовсе: дозаливается
                # руками или повторным прогоном со ссылкой на архив.
                if (got == "MISSING_METADATA" and gap.get("no_screenshot")
                        and not gap.get("prices_short") and setup.shots is None):
                    warnings.append(product["product_id"])
                else:
                    failures.append(f"{product['product_id']} → {got}")
    except (Problem, AppStoreConnectError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1

    if setup.soft:
        print(f"WARNING: не залилось (некритично): {', '.join(setup.soft)} — "
              "включите в App Store Connect руками")

    if warnings:
        print("WARNING: не залилось (некритично): кадр для ревью подписки — "
              + ", ".join(warnings)
              + ". Ссылку на архив с кадрами в запуске не передали; продукт заведён, "
                "но на ревью без кадра не уйдёт")

    if failures:
        print("ERROR: продукты не готовы к отправке: " + "; ".join(failures), file=sys.stderr)
        print("MISSING_METADATA обычно значит, что нет кадра для ревью или цена "
              "проставлена не на все страны.", file=sys.stderr)
        return 1

    if warnings:
        print(f"Подписки заведены: {len(products)}, из них без кадра для ревью: "
              f"{len(warnings)}.")
        return 0
    print(f"Подписки готовы: {len(products)} продуктов в состоянии READY_TO_SUBMIT.")
    return 0


def find_subscription(setup: Subscriptions, group_id: str, product_id: str) -> str:
    for existing in setup.client.get_all(
            f"/subscriptionGroups/{group_id}/subscriptions?limit=100"):
        if existing["attributes"].get("productId") == product_id:
            return existing["id"]
    raise Problem(f"продукта «{product_id}» в App Store Connect нет")


if __name__ == "__main__":
    raise SystemExit(main())
