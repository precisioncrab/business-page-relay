"""Command line entry point: ``business-page-relay <command>``."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence

from pydantic import ValidationError

from business_page_relay import __version__
from business_page_relay.config import (
    ConfigError,
    Settings,
    check_config,
    describe_validation_error,
    load_config,
    load_environ,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="business-page-relay",
        description="Forward new messages from Facebook business Pages to chat apps.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check-config", help="check the config file and the secrets it names"
    )
    commands.add_parser("once", help="poll every source once, send, then exit")
    commands.add_parser("run", help="poll forever")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        settings = Settings()
    except ValidationError as exc:
        detail = describe_validation_error(exc)
        print(f"FAIL invalid environment settings: {detail}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every request URL at INFO, and a webhook URL carries its secret
    # token. Our own lines name routes, event keys and counts only.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if args.command == "check-config":
        return _check_config(settings)

    print("no sources implemented yet")
    return 0


def _check_config(settings: Settings) -> int:
    try:
        config = load_config(settings)
    except ConfigError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 2

    results = check_config(config, load_environ())
    for result in results:
        print(f"{'OK  ' if result.ok else 'FAIL '}{result.message}")
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
