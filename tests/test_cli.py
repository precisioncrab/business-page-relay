"""Tests for the command line."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from business_page_relay import __version__, cli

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


def test_once_prints_placeholder(
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["once"]) == 0
    assert "no sources implemented yet" in capsys.readouterr().out


def test_run_prints_placeholder(
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["run"]) == 0
    assert "no sources implemented yet" in capsys.readouterr().out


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
