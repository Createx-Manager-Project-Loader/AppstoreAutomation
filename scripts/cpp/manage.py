#!/usr/bin/env python3
"""Управление Custom Product Pages: переименование, видимость, удаление черновика."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent))
sys.path.insert(0, str(SCRIPT_DIR.parent / "lib"))

import pages as cpp_pages  # noqa: E402
from upload_screenshots_api import AppStoreConnectClient, require_env  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("edit", "toggle", "delete"))
    parser.add_argument("--page", required=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--visible", default="")
    args = parser.parse_args()

    client = AppStoreConnectClient(
        key_id=require_env("ASC_KEY_ID"),
        issuer_id=require_env("ASC_ISSUER_ID"),
        key_path=Path(require_env("ASC_KEY_PATH")),
    )

    if args.action == "delete":
        cpp_pages.delete_page(client, args.page)
        print(f"CPP {args.page} удалена.")
        return 0

    if args.action == "toggle":
        vis = args.visible.strip().lower() in ("true", "yes", "1", "on")
        cpp_pages.update_page(client, args.page, visible=vis)
        print(f"CPP {args.page}: visible={vis}")
        return 0

    if args.action == "edit":
        cpp_pages.update_page(client, args.page, name=args.name.strip() or None)
        print(f"CPP {args.page} обновлена.")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
