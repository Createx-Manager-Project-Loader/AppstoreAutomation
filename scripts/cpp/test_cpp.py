"""Юнит-тесты модуля Custom Product Pages (CPP) без обращений к Apple."""

import struct
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import pages as cpp_pages  # noqa: E402
import upload as cpp_upload  # noqa: E402


def make_png(w: int, h: int) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return sig + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


class FakeClient:
    def __init__(self):
        self.calls = []

    def request(self, method, path, json=None):
        self.calls.append((method, path, json))
        if method == "GET" and "/appCustomProductPages?" in path:
            return {
                "data": [
                    {
                        "id": "cpp-1",
                        "attributes": {
                            "name": "TikTok Dark",
                            "url": "https://apps.apple.com/app/id123?ppid=abc",
                            "visible": True,
                        },
                        "relationships": {
                            "appCustomProductPageVersions": {"data": [{"id": "ver-1"}]}
                        },
                    }
                ],
                "included": [
                    {
                        "type": "appCustomProductPageVersions",
                        "id": "ver-1",
                        "attributes": {
                            "version": "1",
                            "state": "PREPARE_FOR_SUBMISSION",
                            "deepLink": "myapp://tiktok",
                        },
                    }
                ],
            }
        if method == "GET" and "/appScreenshotSets" in path:
            return {"data": [], "included": [{"type": "appScreenshots"}, {"type": "appScreenshots"}]}
        if method == "POST" and path == "/appCustomProductPages":
            return {
                "data": {"id": "cpp-new", "attributes": {"url": "https://apps.apple.com/app/id123?ppid=new"}},
                "included": [{"type": "appCustomProductPageVersions", "id": "ver-new"}],
            }
        if method == "POST" and path == "/appCustomProductPageLocalizations":
            return {"data": {"id": "loc-new"}}
        return {"data": {"id": "ok"}}

    def get_all(self, path):
        self.calls.append(("GET_ALL", path, None))
        if "appCustomProductPageLocalizations" in path:
            return [{"id": "loc-en", "attributes": {"locale": "en-US", "promotionalText": "Old"}}]
        return []


ok = True


def check(label: str, cond: bool) -> None:
    global ok
    if not cond:
        ok = False
    print(("OK   " if cond else "FAIL ") + label)


c = FakeClient()
items = cpp_pages.list_pages(c, "app-1")
check("list_pages парсит страницу, версию, deepLink и счётчик скринов",
      len(items) == 1
      and items[0]["name"] == "TikTok Dark"
      and items[0]["url"].endswith("ppid=abc")
      and items[0]["versions"][0]["deepLink"] == "myapp://tiktok"
      and items[0]["versions"][0]["localizations"][0]["screenshots"] == 2)

created = cpp_pages.create_page(c, "app-1", "Meta Campaign", "en-US", deep_link="myapp://meta", promo_text="Try now")
check("create_page возвращает id, url и version_id",
      created["id"] == "cpp-new" and created["version_id"] == "ver-new" and "ppid=new" in created["url"])

loc_id = cpp_pages.ensure_localization(c, "ver-1", "en-US", promo_text="New promo")
check("ensure_localization патчит существующую локализацию при смене promo_text",
      loc_id == "loc-en" and any(m == "PATCH" and "/loc-en" in p for m, p, _ in c.calls))

loc_de = cpp_pages.ensure_localization(c, "ver-1", "de-DE", promo_text="Neu")
check("ensure_localization создаёт новую локализацию", loc_de == "loc-new")

with tempfile.TemporaryDirectory() as td:
    zpath = Path(td) / "cpp.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("en-US/iPhone/10.png", make_png(1290, 2796))
        zf.writestr("en-US/iPhone/2.png", make_png(1290, 2796))
        zf.writestr("en-US/iPhone/1.png", make_png(1290, 2796))
        zf.writestr("en-US/iPhone Duo/01.png", make_png(1398, 2034))
        zf.writestr("de-DE/iPad/01.png", make_png(2048, 2732))
    unpacked = cpp_upload.spread_zip(zpath, Path(td) / "out")
    en_iphone = [p.name for p in unpacked["en-US"] if p.name.endswith(("_1.png", "_2.png", "_10.png"))]
    check("spread_zip поддерживает иерархию и естественную сортировку 1, 2, 10",
          sorted(unpacked.keys()) == ["de-DE", "en-US"]
          and len(unpacked["en-US"]) == 4
          and len(unpacked["de-DE"]) == 1
          and [n.split("_", 1)[1] for n in en_iphone] == ["1.png", "2.png", "10.png"])

print("\nИтог:", "всё сходится" if ok else "ЕСТЬ ОШИБКИ")
sys.exit(0 if ok else 1)
