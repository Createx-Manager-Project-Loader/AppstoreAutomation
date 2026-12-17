#!/usr/bin/env python3
"""Читает состояние Custom Product Pages (CPP) в App Store Connect и печатает JSON между маркерами."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent))
sys.path.insert(0, str(SCRIPT_DIR.parent / "lib"))

import pages as cpp_pages  # noqa: E402
from upload_screenshots_api import (  # noqa: E402
    AppStoreConnectClient,
    find_app,
    require_env,
)

BEGIN_MARKER = "<<<CPP-STATE"
END_MARKER = "CPP-STATE>>>"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    client = AppStoreConnectClient(
        key_id=require_env("ASC_KEY_ID"),
        issuer_id=require_env("ASC_ISSUER_ID"),
        key_path=Path(require_env("ASC_KEY_PATH")),
    )
    app = find_app(client, require_env("APP_IDENTIFIER"))
    items = cpp_pages.list_pages(client, app["id"])
    payload = {"pages": items}

    args.out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False)
    args.out.write_text(text + "\n", encoding="utf-8")

    print(f"Найдено CPP-страниц: {len(items)}")
    print(BEGIN_MARKER)
    print(text)
    print(END_MARKER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
