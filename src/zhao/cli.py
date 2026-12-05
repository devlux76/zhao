"""Command-line maintenance for Zhao."""

import argparse
import sys

from zhao.container_check import DockerError, refresh_images


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zhao")
    commands = parser.add_subparsers(required=True)
    images = commands.add_parser("images", help="manage container check images")
    image_commands = images.add_subparsers(required=True)
    image_commands.add_parser("refresh", help="pull or rebuild all pack check images")
    parser.parse_args(argv)
    refreshed = False
    try:
        for image, old, new in refresh_images(warn=lambda message: print(message, file=sys.stderr)):
            refreshed = True
            print(f"{image}  {old or '(absent)'} → {new}")
    except (DockerError, OSError, ValueError) as exc:
        print(f"image refresh failed: {exc}", file=sys.stderr)
        return 1
    if not refreshed:
        print("No check images were refreshed; resolve the warnings and retry.", file=sys.stderr)
        return 1
    return 0
