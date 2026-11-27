"""Command line entry point: ``business-page-relay <command>``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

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
from business_page_relay.runner import HEARTBEAT_NAME, run_forever
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)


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
    commands.add_parser(
        "health", help="exit 0 when the run loop is alive (for Docker)"
    )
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

    if args.command == "run":
        return _run(settings)

    if args.command == "health":
        return _health(settings)

    raise AssertionError(f"unhandled command {args.command!r}")


def _run(settings: Settings) -> int:
    """Check the config, then poll until SIGTERM or Ctrl+C."""
    try:
        config = load_config(settings)
        environ = load_environ()
    except ConfigError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 2

    results = check_config(config, environ)
    for result in results:
        if not result.ok:
            print(f"FAIL {result.message}", file=sys.stderr)
    if not all(result.ok for result in results):
        return 1

    sources = sum(len(page.sources) for page in config.pages)
    logger.info("started: %d pages, %d sources", len(config.pages), sources)

    store = SeenStore(settings.db_path)
    try:
        asyncio.run(
            _serve(config, environ, store, settings.db_path.parent / HEARTBEAT_NAME)
        )
    except KeyboardInterrupt:
        logger.info("stopped by Ctrl+C")
    finally:
        store.close()
    return 0


async def _serve(
    config: RelayConfig,
    environ: Mapping[str, str],
    store: SeenStore,
    heartbeat_path: Path,
) -> None:
    """Run the loop, stopping cleanly on SIGTERM or SIGINT where supported."""
    stop = asyncio.Event()
    handled: list[int] = []
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError, AttributeError, ValueError):
            # Windows has no signal handlers for asyncio: Ctrl+C is a
            # KeyboardInterrupt, which _run catches.
            continue
        handled.append(signum)

    try:
        async with httpx.AsyncClient() as client:
            await run_forever(
                config,
                environ,
                store,
                client,
                stop=stop,
                heartbeat_path=heartbeat_path,
            )
    finally:
        for signum in handled:
            loop.remove_signal_handler(signum)


def _health(settings: Settings) -> int:
    """Exit 0 when the heartbeat file is recent enough for the poll interval."""
    try:
        config = load_config(settings)
    except ConfigError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1

    path = settings.db_path.parent / HEARTBEAT_NAME
    limit = 3 * config.poll_interval_seconds + 60
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        print(
            f"FAIL no heartbeat file at {path}: has the relay started?",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        print(f"FAIL cannot read {path}: {reason}", file=sys.stderr)
        return 1

    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        print(f"FAIL {path} does not hold a time", file=sys.stderr)
        return 1
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)

    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    if age <= limit:
        print(f"OK   heartbeat is {max(age, 0):.0f}s old (limit {limit}s)")
        return 0
    print(
        f"FAIL heartbeat is {age:.0f}s old, the limit is {limit}s:"
        " is the relay still running?",
        file=sys.stderr,
    )
    return 1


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
