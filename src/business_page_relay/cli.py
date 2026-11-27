"""Command line entry point: ``business-page-relay <command>``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Mapping, Sequence

import httpx
from pydantic import ValidationError

from business_page_relay import __version__
from business_page_relay.config import (
    ConfigError,
    RelayConfig,
    Settings,
    check_config,
    describe_validation_error,
    load_config,
    load_environ,
)
from business_page_relay.relay import PollSummary, poll_once
from business_page_relay.store import SeenStore


def _non_negative_int(value: str) -> int:
    """An argparse type that refuses negative numbers with exit code 2."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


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
    once = commands.add_parser(
        "once", help="poll every source once, send, then exit"
    )
    once.add_argument(
        "--backfill",
        type=_non_negative_int,
        default=0,
        metavar="N",
        help="on a Page's first run, send its newest N customer messages",
    )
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

    if args.command == "once":
        return _once(settings, args.backfill)

    print("no sources implemented yet")
    return 0


def _once(settings: Settings, backfill: int) -> int:
    """Poll every source once and print the counts."""
    try:
        config = load_config(settings)
        environ = load_environ()
    except ConfigError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 2

    store = SeenStore(settings.db_path)
    try:
        summary = asyncio.run(_poll(config, environ, store, backfill))
    except ConfigError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()

    print(
        f"pages {summary.pages}, new {summary.new}, sent {summary.sent},"
        f" skipped {summary.skipped}, failed {summary.failed},"
        f" errors {summary.errors}"
    )
    return 0 if summary.failed == 0 and summary.errors == 0 else 1


async def _poll(
    config: RelayConfig,
    environ: Mapping[str, str],
    store: SeenStore,
    backfill: int,
) -> PollSummary:
    """One poll pass with one short-lived HTTP client."""
    async with httpx.AsyncClient() as client:
        return await poll_once(config, environ, store, client, backfill=backfill)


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
