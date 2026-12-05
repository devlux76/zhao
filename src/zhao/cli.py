"""Command-line maintenance for Zhao: ``zhao packs list`` and ``zhao images refresh``."""

from __future__ import annotations

import argparse
import json
import sys

from zhao import checks, plugins


def _cmd_packs_list(as_json: bool) -> int:
    payload = plugins.registry().status()
    if as_json:
        print(json.dumps(payload))
        return 0
    if not payload["packs"]:
        print("No language packs installed.")
    for pack in payload["packs"]:
        exts = ", ".join(pack["extensions"])
        print(f"{pack['language_id']}  {pack['display_name']}  v{pack['pack_version']}  ({exts})")
    if payload["pack_errors"]:
        print("Pack errors:")
        for err in payload["pack_errors"]:
            print(f"  {err['entry_point']} [{err['code']}]: {err['message']}")
    return 0


def _cmd_images_refresh() -> int:
    try:
        refreshed = checks.refresh_images()
    except (checks.DockerError, OSError, ValueError) as exc:
        print(f"image refresh failed: {exc}", file=sys.stderr)
        return 1
    if not refreshed:
        print("No active language packs declare container check images.")
        return 0
    for item in refreshed:
        print(f"{item.image}  {item.old_digest or '(absent)'} -> {item.new_digest}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zhao", description="Command-line maintenance for Zhao.")
    commands = parser.add_subparsers(dest="command", required=True)
    packs = commands.add_parser("packs", help="inspect installed language packs")
    packs_cmd = packs.add_subparsers(dest="packs_command", required=True)
    listing = packs_cmd.add_parser("list", help="list discovered language packs and load errors")
    listing.add_argument("--json", action="store_true", dest="as_json", help="emit JSON output")
    listing.set_defaults(handler=lambda ns: _cmd_packs_list(ns.as_json))
    images = commands.add_parser("images", help="manage container check images")
    images_cmd = images.add_subparsers(dest="images_command", required=True)
    refresh = images_cmd.add_parser("refresh", help="pull or rebuild all pack check images")
    refresh.set_defaults(handler=lambda _ns: _cmd_images_refresh())
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
