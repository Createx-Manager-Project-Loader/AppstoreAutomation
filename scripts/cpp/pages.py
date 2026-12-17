#!/usr/bin/env python3
"""Работа с Custom Product Pages (CPP) через App Store Connect API v1."""

from __future__ import annotations

from typing import Any

EDITABLE_STATES = {"PREPARE_FOR_SUBMISSION", "REJECTED"}


def app_primary_locale(client, app_id: str) -> str:
    payload = client.request(
        "GET", f"/apps/{app_id}?fields[apps]=primaryLocale"
    )
    return str((payload.get("data", {}).get("attributes") or {}).get("primaryLocale") or "en-US")


def list_pages(client, app_id: str) -> list[dict[str, Any]]:
    """Все CPP приложения с версиями, локализациями и количеством скринов."""
    raw_pages: list[dict[str, Any]] = []
    included: list[dict[str, Any]] = []
    next_path: str | None = (
        f"/apps/{app_id}/appCustomProductPages?limit=200"
        "&fields[appCustomProductPages]=name,url,visible"
        "&include=appCustomProductPageVersions"
        "&fields[appCustomProductPageVersions]=version,state,deepLink"
    )
    while next_path:
        response = client.request("GET", next_path)
        raw_pages.extend(response.get("data") or [])
        included.extend(response.get("included") or [])
        next_path = (response.get("links") or {}).get("next")
    versions_by_id = {
        item["id"]: item
        for item in included
        if item.get("type") == "appCustomProductPageVersions"
    }

    pages: list[dict[str, Any]] = []
    for raw_page in raw_pages:
        attrs = raw_page.get("attributes") or {}
        ver_refs = (
            (raw_page.get("relationships") or {})
            .get("appCustomProductPageVersions", {})
            .get("data")
            or []
        )
        versions: list[dict[str, Any]] = []
        raw_versions: list[dict[str, Any]] = []
        missing_ref = any(ref["id"] not in versions_by_id for ref in ver_refs)
        if ver_refs and not missing_ref:
            raw_versions = [versions_by_id[ref["id"]] for ref in ver_refs]
        elif ver_refs:
            raw_versions = client.get_all(
                f"/appCustomProductPages/{raw_page['id']}/appCustomProductPageVersions"
                "?limit=200&fields[appCustomProductPageVersions]=version,state,deepLink"
            )
        for ver in raw_versions:
            v_attrs = ver.get("attributes") or {}
            locs_raw = client.get_all(
                f"/appCustomProductPageVersions/{ver['id']}/appCustomProductPageLocalizations"
                "?limit=200&fields[appCustomProductPageLocalizations]=locale,promotionalText"
            )
            locs: list[dict[str, Any]] = []
            for loc in locs_raw:
                l_attrs = loc.get("attributes") or {}
                shots_count = 0
                try:
                    sets_payload = client.request(
                        "GET",
                        f"/appCustomProductPageLocalizations/{loc['id']}/appScreenshotSets"
                        "?include=appScreenshots&limit=50",
                    )
                    shots_count = sum(
                        1
                        for item in (sets_payload.get("included") or [])
                        if item.get("type") == "appScreenshots"
                    )
                except Exception:
                    shots_count = 0
                locs.append({
                    "id": loc["id"],
                    "locale": l_attrs.get("locale") or "",
                    "promotionalText": l_attrs.get("promotionalText") or "",
                    "screenshots": shots_count,
                })
            versions.append({
                "id": ver["id"],
                "version": str(v_attrs.get("version") or ""),
                "state": str(v_attrs.get("state") or ""),
                "deepLink": v_attrs.get("deepLink") or "",
                "localizations": sorted(locs, key=lambda item: item["locale"]),
            })
        versions.sort(key=lambda item: int(item["version"]) if item["version"].isdigit() else 0, reverse=True)
        pages.append({
            "id": raw_page["id"],
            "name": attrs.get("name") or "",
            "url": attrs.get("url") or "",
            "visible": bool(attrs.get("visible", True)),
            "versions": versions,
        })
    return pages


def create_page(
    client,
    app_id: str,
    name: str,
    locale: str,
    deep_link: str = "",
    promo_text: str = "",
) -> dict[str, Any]:
    """Создаёт новую CPP сразу с первой версией и базовой локализацией."""
    ver_local_id = "${new-cpp-version}"
    loc_local_id = "${new-cpp-localization}"

    ver_attrs: dict[str, Any] = {}
    if deep_link.strip():
        ver_attrs["deepLink"] = deep_link.strip()

    loc_attrs: dict[str, Any] = {"locale": locale}
    if promo_text.strip():
        loc_attrs["promotionalText"] = promo_text.strip()

    payload = {
        "data": {
            "type": "appCustomProductPages",
            "attributes": {"name": name.strip()},
            "relationships": {
                "app": {"data": {"type": "apps", "id": app_id}},
                "appCustomProductPageVersions": {
                    "data": [{"type": "appCustomProductPageVersions", "id": ver_local_id}]
                },
            },
        },
        "included": [
            {
                "type": "appCustomProductPageVersions",
                "id": ver_local_id,
                **({"attributes": ver_attrs} if ver_attrs else {}),
                "relationships": {
                    "appCustomProductPageLocalizations": {
                        "data": [{"type": "appCustomProductPageLocalizations", "id": loc_local_id}]
                    }
                },
            },
            {
                "type": "appCustomProductPageLocalizations",
                "id": loc_local_id,
                "attributes": loc_attrs,
            },
        ],
    }
    response = client.request("POST", "/appCustomProductPages", json=payload)
    page_data = response.get("data") or {}
    included = response.get("included") or []
    version = next((i for i in included if i.get("type") == "appCustomProductPageVersions"), None)
    if version is None:
        # Fallback: прочитать созданную версию отдельно
        vers = client.get_all(f"/appCustomProductPages/{page_data['id']}/appCustomProductPageVersions?limit=5")
        version = vers[0] if vers else None
    return {
        "id": page_data.get("id", ""),
        "url": (page_data.get("attributes") or {}).get("url") or "",
        "version_id": version["id"] if version else "",
    }


def create_version(client, page_id: str, deep_link: str = "") -> str:
    attrs: dict[str, Any] = {}
    if deep_link.strip():
        attrs["deepLink"] = deep_link.strip()
    body: dict[str, Any] = {
        "data": {
            "type": "appCustomProductPageVersions",
            "relationships": {
                "appCustomProductPage": {
                    "data": {"type": "appCustomProductPages", "id": page_id}
                }
            },
        }
    }
    if attrs:
        body["data"]["attributes"] = attrs
    resp = client.request("POST", "/appCustomProductPageVersions", json=body)
    return resp["data"]["id"]


def update_page(client, page_id: str, name: str | None = None, visible: bool | None = None) -> None:
    attrs: dict[str, Any] = {}
    if name is not None and name.strip():
        attrs["name"] = name.strip()
    if visible is not None:
        attrs["visible"] = visible
    if not attrs:
        return
    client.request(
        "PATCH",
        f"/appCustomProductPages/{page_id}",
        json={"data": {"type": "appCustomProductPages", "id": page_id, "attributes": attrs}},
    )


def update_version(client, version_id: str, deep_link: str | None = None) -> None:
    if deep_link is None:
        return
    attrs = {"deepLink": deep_link.strip() or None}
    client.request(
        "PATCH",
        f"/appCustomProductPageVersions/{version_id}",
        json={"data": {"type": "appCustomProductPageVersions", "id": version_id, "attributes": attrs}},
    )


def delete_page(client, page_id: str) -> None:
    client.request("DELETE", f"/appCustomProductPages/{page_id}")


def ensure_localization(
    client,
    version_id: str,
    locale: str,
    promo_text: str | None = None,
    clear_promo: bool = False,
) -> str:
    existing_locs = client.get_all(
        f"/appCustomProductPageVersions/{version_id}/appCustomProductPageLocalizations"
        "?limit=200&fields[appCustomProductPageLocalizations]=locale,promotionalText"
    )
    for loc in existing_locs:
        if (loc.get("attributes") or {}).get("locale") == locale:
            if promo_text is not None or clear_promo:
                clean = (promo_text or "").strip()
                current = (loc.get("attributes") or {}).get("promotionalText") or ""
                # Пустой текст — только по явной просьбе очистить, иначе не трогаем.
                if (clean and clean != current) or (clear_promo and not clean and current):
                    client.request(
                        "PATCH",
                        f"/appCustomProductPageLocalizations/{loc['id']}",
                        json={
                            "data": {
                                "type": "appCustomProductPageLocalizations",
                                "id": loc["id"],
                                "attributes": {"promotionalText": clean or None},
                            }
                        },
                    )
            return loc["id"]

    attrs: dict[str, Any] = {"locale": locale}
    if promo_text is not None and promo_text.strip():
        attrs["promotionalText"] = promo_text.strip()
    created = client.request(
        "POST",
        "/appCustomProductPageLocalizations",
        json={
            "data": {
                "type": "appCustomProductPageLocalizations",
                "attributes": attrs,
                "relationships": {
                    "appCustomProductPageVersion": {
                        "data": {"type": "appCustomProductPageVersions", "id": version_id}
                    }
                },
            }
        },
    )
    return created["data"]["id"]
