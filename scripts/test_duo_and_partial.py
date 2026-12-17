"""Tests for iPhone Duo display types, device-subfolder sorting, and partial card updates."""

import io
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
FIRST_RELEASE_DIR = SCRIPTS_DIR / "first_release"
os.environ.setdefault("AUTOMATION_CONFIG_PATH", "/dev/null")
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(FIRST_RELEASE_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "lib"))

import prepare_metadata as pm  # noqa: E402
import upload_screenshots_api as api  # noqa: E402
import build_metadata as bm  # noqa: E402
import guard  # noqa: E402
from setup_app import Setup  # noqa: E402
from setup_subscriptions import Subscriptions, text_updates_from  # noqa: E402


def make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


class FakeClient:
    def __init__(self, detail=None, existing_sub_shot=None, sub_localizations=None):
        self.detail = detail
        self.existing_sub_shot = existing_sub_shot
        self.sub_localizations = sub_localizations or []
        self.calls = []
        self.localizations = [
            {"id": "loc-1", "attributes": {"locale": "en-US", "supportUrl": "", "marketingUrl": ""}},
            {"id": "loc-2", "attributes": {"locale": "de-DE", "supportUrl": "", "marketingUrl": ""}},
        ]
        self.version_attrs = {"copyright": "Old"}

    def request(self, method, path, json=None):
        self.calls.append((method, path, json))
        if method == "GET" and path.endswith("/appStoreReviewDetail"):
            if self.detail is None:
                raise api.AppStoreConnectError(f"GET {path} failed with 404")
            return {"data": {"id": "rev-1", "attributes": self.detail}}
        if method == "GET" and "fields[appStoreVersions]=copyright" in path:
            return {"data": {"id": "ver-1", "attributes": dict(self.version_attrs)}}
        if method == "PATCH" and path == "/appStoreVersions/ver-1":
            self.version_attrs.update(json["data"]["attributes"])
            return {"data": {"id": "ver-1", "attributes": dict(self.version_attrs)}}
        if method == "PATCH" and path.startswith("/appStoreVersionLocalizations/"):
            lid = path.rsplit("/", 1)[1]
            for loc in self.localizations:
                if loc["id"] == lid:
                    loc["attributes"].update(json["data"]["attributes"])
            return {"data": {"id": lid}}
        if method == "GET" and path.endswith("/appStoreReviewScreenshot"):
            if self.existing_sub_shot:
                return {"data": {"id": self.existing_sub_shot}}
            raise api.AppStoreConnectError(f"GET {path} failed with 404")
        if method == "POST" and path == "/subscriptionAppStoreReviewScreenshots":
            return {"data": {"id": "new-shot-1", "attributes": {"uploadOperations": []}}}
        if method == "DELETE":
            return {}
        if method == "PATCH":
            return {"data": {"id": "ok"}}
        return {"data": {"id": "ok"}}

    def get_all(self, path):
        self.calls.append(("GET_ALL", path, None))
        if "appStoreVersionLocalizations" in path:
            return self.localizations
        if "subscriptionLocalizations" in path:
            return self.sub_localizations
        return []

    def upload_operation(self, op, image_path):
        pass


class DuoAndPartialTests(unittest.TestCase):
    def test_iphone_duo_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            for idx, (w, h) in enumerate(((1398, 2034), (2034, 1398), (2007, 2853), (2853, 2007))):
                p = Path(tmp) / f"duo_{idx}.png"
                p.write_bytes(make_png(w, h))
                self.assertEqual(api.display_type_for_image(p), "APP_IPHONE_DUO")

    def test_limit_ten_per_display_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "en-US"
            d.mkdir()
            for i in range(11):
                (d / f"{i + 1:02d}.png").write_bytes(make_png(1398, 2034))
            with self.assertRaisesRegex(api.AppStoreConnectError, "APP_IPHONE_DUO.*11"):
                api.grouped_images(d)

    def test_device_prefix_sorting(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("Duo/en-US/01.png", make_png(1398, 2034))
            z.writestr("Duo/en-US/02.png", make_png(2007, 2853))
            z.writestr("iPhone/en-US/01.png", make_png(1290, 2796))
            z.writestr("iPhone/en-US/02.png", make_png(1290, 2796))
        buf.seek(0)
        with zipfile.ZipFile(buf, "r") as z:
            members = sorted(
                pm.safe_zip_members(z),
                key=lambda item: (
                    item[1],
                    pm.screenshot_name_key(pm.device_prefix_for_member(item[0].filename)),
                    pm.screenshot_name_key(item[2]),
                ),
            )
        names = [m[0].filename for m in members]
        self.assertEqual(
            names,
            [
                "Duo/en-US/01.png",
                "Duo/en-US/02.png",
                "iPhone/en-US/01.png",
                "iPhone/en-US/02.png",
            ],
        )

    def test_wanted_review_partial_preserves_demo_flag(self):
        setup = Setup.__new__(Setup)
        setup.client = FakeClient(detail={"notes": "old", "demoAccountRequired": True})
        setup.listing = {
            "meta": {"partial_update": True},
            "review_info": {"notes": {"value": "Updated notes", "status": "confirmed"}},
        }
        setup.skipped = []
        setup._version_id = "ver-1"
        want = setup.wanted_review()
        self.assertEqual(want, {"notes": "Updated notes"})
        self.assertNotIn("demoAccountRequired", want)
        setup.set_review(want)
        patch_calls = [c for c in setup.client.calls if c[0] == "PATCH"]
        self.assertEqual(len(patch_calls), 1)
        self.assertNotIn("demoAccountRequired", patch_calls[0][2]["data"]["attributes"])

        # POST path still supplies demoAccountRequired: False by default
        fresh = Setup.__new__(Setup)
        fresh.client = FakeClient(detail=None)
        fresh.listing = setup.listing
        fresh.skipped = []
        fresh._version_id = "ver-1"
        fresh.set_review(fresh.wanted_review())
        post_calls = [c for c in fresh.client.calls if c[0] == "POST"]
        self.assertIs(post_calls[0][2]["data"]["attributes"]["demoAccountRequired"], False)

    def test_partial_build_metadata_and_direct_url_steps(self):
        listing = {
            "meta": {"partial_update": True, "locale": "en-US"},
            "review_info": {"notes": {"value": "Check paywall", "status": "confirmed"}},
            "version": {
                "support_url": {"value": "https://example.com/support", "status": "confirmed"},
                "marketing_url": {"value": "https://example.com", "status": "confirmed"},
                "copyright": {"value": "2026 Createx", "status": "confirmed"},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            res = bm.build(listing, out)
            self.assertEqual(res["written"], [])
            self.assertFalse(any((out / "metadata").rglob("*.txt")))

        setup = Setup.__new__(Setup)
        setup.client = FakeClient()
        setup.listing = listing
        setup.skipped = []
        setup._version_id = "ver-1"
        steps = setup.steps()
        names = [s.name for s in steps]
        self.assertEqual(names, ["информация для ревью", "копирайт", "Support URL", "Marketing URL"])
        for step in steps[1:]:
            step.apply(step.want)
            self.assertEqual(step.read(), step.want)

    def test_subscription_screenshot_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            shots = Path(tmp)
            (shots / "com.app.week.png").write_bytes(make_png(640, 920))
            client = FakeClient(existing_sub_shot="old-shot-9")
            sub = Subscriptions(client, "app-1", {}, "en-US", shots)
            sub.screenshot("sub-1", "com.app.week", overwrite=False)
            self.assertFalse(any(c[0] == "DELETE" for c in client.calls))

            sub.screenshot("sub-1", "com.app.week", overwrite=True)
            self.assertTrue(any(c[0] == "DELETE" and c[1].endswith("/old-shot-9") for c in client.calls))
            self.assertTrue(any(c[0] == "POST" and c[1] == "/subscriptionAppStoreReviewScreenshots" for c in client.calls))

    def test_manual_texts_with_explicit_locale(self):
        import json

        listing = {
            "meta": {"partial_update": True, "locale": "ru", "explicit_locale": True},
            "app_information": {
                "name": {"value": "Локатор", "status": "confirmed"},
                "subtitle": {"value": "Семья рядом", "status": "confirmed"},
            },
            "version": {
                "keywords": {"value": "gps,семья,дети", "status": "confirmed"},
                "description": {"value": "Полное описание", "status": "confirmed"},
                "promotional_text": {"value": "Скидка 50%", "status": "confirmed"},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            res = bm.build(listing, out)
            self.assertEqual(
                sorted(res["written"]),
                [
                    "ru/description.txt",
                    "ru/keywords.txt",
                    "ru/name.txt",
                    "ru/promotional_text.txt",
                    "ru/subtitle.txt",
                ],
            )
            opts = json.loads((out / "deliver_options.json").read_text(encoding="utf-8"))
            self.assertEqual(opts["locale"], "ru")
            self.assertIs(opts["explicit_locale"], True)

    def test_subscription_text_updates_and_overwrite(self):
        listing = {
            "subscriptions": {
                "update_only": True,
                "products": [
                    {
                        "id": {"value": "com.app.week", "status": "confirmed"},
                        "display_name": {"value": "Неделя PRO", "status": "confirmed"},
                        "description": {"value": "Полный доступ на 7 дней", "status": "confirmed"},
                    }
                ],
            }
        }
        items, skipped = text_updates_from(listing)
        self.assertEqual(skipped, [])
        self.assertEqual(
            items,
            [
                {
                    "product_id": "com.app.week",
                    "display_name": "Неделя PRO",
                    "description": "Полный доступ на 7 дней",
                }
            ],
        )

        client = FakeClient(
            sub_localizations=[
                {
                    "id": "sloc-1",
                    "attributes": {"locale": "en-US", "name": "Old Name", "description": "Old Desc"},
                }
            ]
        )
        sub = Subscriptions(client, "app-1", listing, "en-US", None)
        sub.localization("sub-1", items[0], overwrite=False)
        self.assertFalse(any(c[0] in ("PATCH", "POST") for c in client.calls))

        sub.localization("sub-1", items[0], overwrite=True)
        patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/subscriptionLocalizations/sloc-1"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(
            patches[0][2]["data"]["attributes"],
            {"name": "Неделя PRO", "description": "Полный доступ на 7 дней"},
        )


if __name__ == "__main__":
    unittest.main()
