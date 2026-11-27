"""Tests for the command line."""

from __future__ import annotations

import json
import textwrap
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from business_page_relay import __version__, cli
from business_page_relay.store import SeenStore

RELAY_YAML = """\
graph_api_version: v26.0
poll_interval_seconds: 60
pages:
  - id: "100000000000001"
    name: Example Farm
    token_env: PAGE_TOKEN_EXAMPLE_FARM
    sources: [messenger]
    routes: [discord_farm]
routes:
  discord_farm:
    type: discord
    webhook_env: DISCORD_WEBHOOK_FARM
alerts:
  routes: [discord_farm]
"""

BROKEN_YAML = """\
pages:
  - id: [unclosed
"""

CURSOR = "2026-11-27T09:00:00+00:00"

# Two customer messages after CURSOR, so `once` sends two Discord posts.
TWO_NEW = {
    "data": [
        {
            "id": "t_100000000000010",
            "updated_time": "2026-11-27T09:05:00+0000",
            "messages": {
                "data": [
                    {
                        "id": "m_100000000000020",
                        "created_time": "2026-11-27T09:02:00+0000",
                        "from": {
                            "id": "100000000000004",
                            "name": "Test Customer",
                        },
                        "message": "Do you have eggs?",
                    },
                    {
                        "id": "m_100000000000021",
                        "created_time": "2026-11-27T09:03:00+0000",
                        "from": {
                            "id": "100000000000004",
                            "name": "Test Customer",
                        },
                        "message": "Any eggs today?",
                    },
                ]
            },
        }
    ]
}


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI at a temp config and clear the secrets it names."""
    path = tmp_path / "relay.yaml"
    path.write_text(textwrap.dedent(RELAY_YAML), encoding="utf-8")
    monkeypatch.setenv("RELAY_CONFIG_PATH", str(path))
    monkeypatch.setenv("RELAY_DB_PATH", str(tmp_path / "relay.db"))
    for name in ("PAGE_TOKEN_EXAMPLE_FARM", "DISCORD_WEBHOOK_FARM"):
        monkeypatch.delenv(name, raising=False)
    # Run in tmp_path so a real .env in the working folder is never read.
    monkeypatch.chdir(tmp_path)
    return path


def set_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAGE_TOKEN_EXAMPLE_FARM", "page-token")
    monkeypatch.setenv("DISCORD_WEBHOOK_FARM", "https://discord.example/hook")


def seed_cursor(db_path: Path, value: str = CURSOR) -> None:
    """Store a Messenger cursor, as an earlier `once` would have."""
    store = SeenStore(db_path)
    try:
        store.set_cursor("100000000000001", "messenger", value)
    finally:
        store.close()


def install_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    """Give the CLI's own AsyncClient a MockTransport; return what it sent."""
    real_client = httpx.AsyncClient
    recorded: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(wrapped))

    monkeypatch.setattr(cli.httpx, "AsyncClient", factory)
    return recorded


def json_ok(body: Any) -> Callable[[httpx.Request], httpx.Response]:
    """Answer every request with ``body``: Graph pages are read, posts succeed."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return handler


def graph_requests(requests: list[httpx.Request]) -> list[httpx.Request]:
    return [
        request
        for request in requests
        if request.url.host == "graph.facebook.com"
    ]


def discord_posts(requests: list[httpx.Request]) -> list[dict[str, Any]]:
    return [
        json.loads(request.content)
        for request in requests
        if request.url.host == "discord.example"
    ]


def test_check_config_good_exits_zero(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_secrets(monkeypatch)

    assert cli.main(["check-config"]) == 0

    out = capsys.readouterr().out
    assert "OK  " in out
    assert "FAIL" not in out


def test_check_config_missing_secret_exits_one(
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["check-config"]) == 1

    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "PAGE_TOKEN_EXAMPLE_FARM" in out
    assert "missing" in out


def test_check_config_broken_yaml_exits_two_without_traceback(
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_file.write_text(textwrap.dedent(BROKEN_YAML), encoding="utf-8")

    assert cli.main(["check-config"]) == 2

    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert "relay.yaml" in captured.out + captured.err


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])

    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == __version__ == "0.1.0"


def test_once_polls_sends_and_prints_the_counts(
    config_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test 26: one poll, two posts, one summary line, exit 0."""
    set_secrets(monkeypatch)
    seed_cursor(tmp_path / "relay.db")
    requests = install_transport(monkeypatch, json_ok(TWO_NEW))

    assert cli.main(["once"]) == 0

    out = capsys.readouterr().out
    assert (
        "pages 1, new 2, sent 2, skipped 0, failed 0, errors 0" in out
    )
    assert len(graph_requests(requests)) == 1
    assert len(discord_posts(requests)) == 2


def test_once_with_a_negative_backfill_exits_two(
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test 27: argparse refuses a negative backfill with exit code 2."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["once", "--backfill", "-1"])

    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "must be 0 or more" in err
    assert "Traceback" not in err


def test_once_exits_one_when_a_post_fails_and_keeps_the_cursor(
    config_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed Discord post is counted, exits 1, and leaves the cursor."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.facebook.com":
            return httpx.Response(200, json=TWO_NEW)
        return httpx.Response(404)

    set_secrets(monkeypatch)
    seed_cursor(tmp_path / "relay.db")
    install_transport(monkeypatch, handler)

    assert cli.main(["once"]) == 1

    out = capsys.readouterr().out
    assert "pages 1, new 2, sent 0, skipped 0, failed 2, errors 0" in out
    store = SeenStore(tmp_path / "relay.db")
    try:
        assert store.get_cursor("100000000000001", "messenger") == CURSOR
    finally:
        store.close()


def test_once_with_a_missing_secret_exits_two_without_requests(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing webhook secret fails before any request is made."""
    monkeypatch.setenv("PAGE_TOKEN_EXAMPLE_FARM", "page-token")
    requests = install_transport(monkeypatch, json_ok(TWO_NEW))

    assert cli.main(["once"]) == 2

    err = capsys.readouterr().err
    assert "FAIL" in err
    assert "DISCORD_WEBHOOK_FARM" in err
    assert requests == []


def test_run_with_a_missing_secret_exits_one_without_requests(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test 23: a broken container fails loudly before the loop starts."""
    monkeypatch.setenv("PAGE_TOKEN_EXAMPLE_FARM", "page-token")
    requests = install_transport(monkeypatch, json_ok(TWO_NEW))

    assert cli.main(["run"]) == 1

    err = capsys.readouterr().err
    assert "FAIL" in err
    assert "DISCORD_WEBHOOK_FARM" in err
    assert requests == []


def test_health_exits_zero_with_a_fresh_heartbeat(
    config_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test 24: a heartbeat from this moment is fine."""
    stamp = datetime.now(timezone.utc).isoformat()
    (tmp_path / "heartbeat").write_text(stamp, encoding="utf-8")

    assert cli.main(["health"]) == 0

    out = capsys.readouterr().out
    assert "OK" in out
    assert "heartbeat" in out


def test_health_exits_one_with_an_old_heartbeat(
    config_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test 24: older than 3 * 60 + 60 seconds is stale."""
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=241)).isoformat()
    (tmp_path / "heartbeat").write_text(stamp, encoding="utf-8")

    assert cli.main(["health"]) == 1

    err = capsys.readouterr().err
    assert "FAIL" in err
    assert "240s" in err


def test_health_exits_one_without_a_heartbeat(
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test 24: no heartbeat file at all means the loop never started."""
    assert cli.main(["health"]) == 1

    err = capsys.readouterr().err
    assert "FAIL" in err
    assert "heartbeat" in err


def test_check_config_sees_secrets_in_env_file(
    config_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text(
        "PAGE_TOKEN_EXAMPLE_FARM=page-token\n"
        "DISCORD_WEBHOOK_FARM=https://discord.example/hook\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    assert cli.main(["check-config"]) == 0
