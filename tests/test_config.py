"""Tests for loading the YAML file and for check-config."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from business_page_relay.config import (
    CheckResult,
    ConfigError,
    DiscordRoute,
    RelayConfig,
    Settings,
    check_config,
    load_config,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

GOOD_ENV = {
    "PAGE_TOKEN_EXAMPLE_FARM": "page-token",
    "DISCORD_WEBHOOK_FARM": "https://discord.example/api/webhooks/1/token",
}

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


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "relay.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def load(tmp_path: Path, text: str = RELAY_YAML) -> RelayConfig:
    path = write_config(tmp_path, text)
    return load_config(Settings(config_path=path, db_path=tmp_path / "relay.db"))


def failing(results: list[CheckResult]) -> list[str]:
    return [result.message for result in results if not result.ok]


def test_example_yaml_loads(tmp_path: Path) -> None:
    settings = Settings(
        config_path=REPO_ROOT / "relay.example.yaml",
        db_path=tmp_path / "relay.db",
    )
    config = load_config(settings)

    assert config.poll_interval_seconds == 60
    assert len(config.pages) == 1
    assert config.pages[0].id == "100000000000001"
    assert config.pages[0].sources == ["messenger"]
    assert isinstance(config.routes["discord_farm"], DiscordRoute)
    assert config.routes["discord_farm"].webhook_env == "DISCORD_WEBHOOK_FARM"


def test_poll_interval_below_minimum_fails(tmp_path: Path) -> None:
    text = RELAY_YAML.replace("poll_interval_seconds: 60", "poll_interval_seconds: 10")
    with pytest.raises(ConfigError, match="poll_interval_seconds"):
        load(tmp_path, text)


def test_page_id_must_be_digits(tmp_path: Path) -> None:
    text = RELAY_YAML.replace('id: "100000000000001"', 'id: "abc"')
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, text)
    assert "digits" in str(excinfo.value)


def test_duplicate_page_ids_are_reported(tmp_path: Path) -> None:
    second_page = """\
  - id: "100000000000001"
    name: Second Farm
    token_env: PAGE_TOKEN_EXAMPLE_FARM
    sources: [messenger]
    routes: [discord_farm]
"""
    text = RELAY_YAML.replace(
        "    routes: [discord_farm]\n",
        "    routes: [discord_farm]\n" + second_page,
    )
    config = load(tmp_path, text)

    messages = failing(check_config(config, GOOD_ENV))
    assert any("100000000000001" in message for message in messages)


def test_page_naming_unknown_route_is_reported(tmp_path: Path) -> None:
    text = RELAY_YAML.replace("    routes: [discord_farm]", "    routes: [nope]")
    config = load(tmp_path, text)

    messages = failing(check_config(config, GOOD_ENV))
    assert any("nope" in message for message in messages)


def test_missing_env_var_is_reported_as_missing(tmp_path: Path) -> None:
    config = load(tmp_path)
    environ = {k: v for k, v in GOOD_ENV.items() if k != "PAGE_TOKEN_EXAMPLE_FARM"}

    messages = failing(check_config(config, environ))
    assert any(
        "PAGE_TOKEN_EXAMPLE_FARM" in message and "missing" in message
        for message in messages
    )


def test_empty_env_var_counts_as_missing(tmp_path: Path) -> None:
    config = load(tmp_path)
    environ = dict(GOOD_ENV, DISCORD_WEBHOOK_FARM="  ")

    messages = failing(check_config(config, environ))
    assert any(
        "DISCORD_WEBHOOK_FARM" in message and "missing" in message
        for message in messages
    )


def test_check_never_echoes_a_secret(tmp_path: Path) -> None:
    config = load(tmp_path)
    environ = dict(GOOD_ENV, PAGE_TOKEN_EXAMPLE_FARM="secret-value-123")

    results = check_config(config, environ)

    assert all(result.ok for result in results)
    for result in results:
        assert "secret-value-123" not in result.message
        assert "123" not in result.message


def test_all_set_every_result_is_ok(tmp_path: Path) -> None:
    config = load(tmp_path)

    results = check_config(config, GOOD_ENV)

    assert results
    assert failing(results) == []


def test_unknown_route_type_fails(tmp_path: Path) -> None:
    text = RELAY_YAML.replace("type: discord", "type: carrier-pigeon")
    with pytest.raises(ConfigError, match="carrier-pigeon"):
        load(tmp_path, text)


def test_unquoted_page_id_is_accepted(tmp_path: Path) -> None:
    text = RELAY_YAML.replace('id: "100000000000001"', "id: 100000000000001")
    config = load(tmp_path, text)

    assert config.pages[0].id == "100000000000001"


def test_load_environ_reads_env_file_and_env_wins(tmp_path: Path) -> None:
    from business_page_relay.config import load_environ

    env_file = tmp_path / ".env"
    env_file.write_text("FROM_FILE=file\nBOTH=file\n", encoding="utf-8")

    merged = load_environ({"BOTH": "env"}, env_file)

    assert merged["FROM_FILE"] == "file"
    assert merged["BOTH"] == "env"


def test_load_environ_without_env_file(tmp_path: Path) -> None:
    from business_page_relay.config import load_environ

    assert load_environ({"A": "1"}, tmp_path / "missing.env") == {"A": "1"}
