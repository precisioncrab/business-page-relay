"""Configuration for the relay.

Two layers:

1. :class:`Settings` comes from the environment (and an optional ``.env`` file).
2. :class:`RelayConfig` comes from the YAML file that ``Settings.config_path``
   points at.

Secrets never live in the YAML: it only names the environment variable that
holds each one, so the YAML can be shared and reviewed safely.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Union

import yaml
from dotenv import dotenv_values
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

SOURCE_NAMES: tuple[str, ...] = (
    "messenger",
    "comments",
    "instagram_dm",
    "instagram_comments",
)

SourceName = Literal["messenger", "comments", "instagram_dm", "instagram_comments"]

ENV_FILE = ".env"


class Settings(BaseSettings):
    """Process settings, read from the environment with the ``RELAY_`` prefix."""

    model_config = SettingsConfigDict(
        env_prefix="RELAY_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    config_path: Path = Path("/data/relay.yaml")
    db_path: Path = Path("/data/relay.db")
    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _known_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in logging.getLevelNamesMapping():
            raise ValueError("not a logging level name")
        return level


class _RouteBase(BaseModel):
    """Shared settings for every route type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    @property
    def env_names(self) -> tuple[str, ...]:
        """Names of the environment variables that hold this route's secrets."""
        raise NotImplementedError


class DiscordRoute(_RouteBase):
    type: Literal["discord"]
    webhook_env: str

    @property
    def env_names(self) -> tuple[str, ...]:
        return (self.webhook_env,)


class TelegramRoute(_RouteBase):
    type: Literal["telegram"]
    token_env: str
    chat_id: str

    @property
    def env_names(self) -> tuple[str, ...]:
        return (self.token_env,)


class XmppRoute(_RouteBase):
    type: Literal["xmpp"]
    jid: str
    password_env: str
    to: str

    @property
    def env_names(self) -> tuple[str, ...]:
        return (self.password_env,)


class MatrixRoute(_RouteBase):
    type: Literal["matrix"]
    homeserver: str
    token_env: str
    room_id: str

    @property
    def env_names(self) -> tuple[str, ...]:
        return (self.token_env,)


RouteConfig = Annotated[
    Union[DiscordRoute, TelegramRoute, XmppRoute, MatrixRoute],
    Field(discriminator="type"),
]


class Page(BaseModel):
    """One Facebook Page to watch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    token_env: str
    sources: list[SourceName]
    routes: list[str]

    @field_validator("id", mode="before")
    @classmethod
    def _id_from_int(cls, value: Any) -> Any:
        # An unquoted all-digit id in YAML loads as an int; accept it.
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value

    @field_validator("id")
    @classmethod
    def _digits_only(cls, value: str) -> str:
        if not (value and value.isdigit()):
            raise ValueError("page id must be a string of digits")
        return value

    @field_validator("name", "token_env")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class Alerts(BaseModel):
    """Where health alerts go."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    routes: list[str] = Field(default_factory=list)


class RelayConfig(BaseModel):
    """The whole YAML file: Page list, routes and alert targets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    graph_api_version: str = Field(default="v26.0", pattern=r"^v\d+\.\d+$")
    poll_interval_seconds: int = Field(default=60, ge=30, le=3600)
    pages: list[Page]
    routes: dict[str, RouteConfig]
    alerts: Alerts = Field(default_factory=Alerts)


def load_environ(
    environ: Mapping[str, str] | None = None, env_file: str | Path = ENV_FILE
) -> dict[str, str]:
    """The environment plus the ``.env`` file, so secrets kept there are seen.

    Real environment variables win over the file, the same order
    :class:`Settings` uses.
    """
    merged: dict[str, str] = {}
    path = Path(env_file)
    if path.is_file():
        values = dotenv_values(path, encoding="utf-8")
        merged.update({k: v for k, v in values.items() if v is not None})
    merged.update(os.environ if environ is None else environ)
    return merged


class ConfigError(Exception):
    """The YAML file is missing, unreadable, or invalid."""


def describe_validation_error(exc: ValidationError) -> str:
    """Flatten a pydantic error into one line, without echoing input values."""
    parts: list[str] = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(item) for item in error["loc"]) or "(root)"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def load_config(settings: Settings | None = None) -> RelayConfig:
    """Read and validate the YAML file named by ``settings``."""
    settings = settings if settings is not None else Settings()
    path = Path(settings.config_path)
    try:
        with path.open("r", encoding="utf-8") as handle:
            data: Any = yaml.safe_load(handle)
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        raise ConfigError(f"{path}: cannot read the config file ({reason})") from exc
    except yaml.YAMLError as exc:
        detail = " ".join(str(exc).split())
        raise ConfigError(f"{path}: invalid YAML: {detail}") from exc

    if not isinstance(data, dict):
        kind = "nothing" if data is None else type(data).__name__
        raise ConfigError(f"{path}: expected a mapping at the top level, got {kind}")

    try:
        return RelayConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path}: {describe_validation_error(exc)}") from exc


@dataclass(frozen=True)
class CheckResult:
    """One line of ``check-config`` output."""

    ok: bool
    message: str


def check_config(
    config: RelayConfig, environ: Mapping[str, str]
) -> list[CheckResult]:
    """Cross-check a loaded config against itself and the environment.

    Messages name the Page or route and the environment variable, and never
    include a secret value.
    """
    results: list[CheckResult] = []
    results.extend(_check_pages(config.pages))
    results.extend(_check_route_references(config))
    results.extend(_check_env_vars(config, environ))
    return results


def _check_pages(pages: list[Page]) -> list[CheckResult]:
    results: list[CheckResult] = []
    seen_ids: dict[str, str] = {}
    seen_names: dict[str, str] = {}

    for page in pages:
        problems: list[str] = []
        if not (page.id and page.id.isdigit()):
            problems.append(f"id {page.id!r} is not a string of digits")
        owner = seen_ids.get(page.id)
        if owner is not None:
            problems.append(f"id {page.id} is already used by page {owner!r}")
        else:
            seen_ids[page.id] = page.name
        if page.name in seen_names:
            problems.append("name is already used by another Page")
        else:
            seen_names[page.name] = page.id

        if problems:
            results.append(
                CheckResult(False, f"page {page.name!r}: " + "; ".join(problems))
            )
        else:
            results.append(
                CheckResult(
                    True,
                    f"page {page.name!r}: id {page.id} is unique and all digits",
                )
            )

        if page.sources:
            results.append(
                CheckResult(
                    True,
                    f"page {page.name!r}: sources {', '.join(page.sources)}",
                )
            )
        else:
            results.append(CheckResult(False, f"page {page.name!r}: names no source"))

        if page.routes:
            results.append(
                CheckResult(
                    True,
                    f"page {page.name!r}: routes {', '.join(page.routes)}",
                )
            )
        else:
            results.append(CheckResult(False, f"page {page.name!r}: names no route"))

    return results


def _check_route_references(config: RelayConfig) -> list[CheckResult]:
    results: list[CheckResult] = []
    for page in config.pages:
        for route_name in page.routes:
            results.append(_route_defined(config, f"page {page.name!r}", route_name))
    for route_name in config.alerts.routes:
        results.append(_route_defined(config, "alerts", route_name))
    return results


def _route_defined(config: RelayConfig, owner: str, route_name: str) -> CheckResult:
    if route_name in config.routes:
        return CheckResult(True, f"{owner}: route {route_name!r} is defined")
    return CheckResult(
        False, f"{owner}: route {route_name!r} is not defined in routes"
    )


def _check_env_vars(
    config: RelayConfig, environ: Mapping[str, str]
) -> list[CheckResult]:
    results: list[CheckResult] = []
    for page in config.pages:
        results.append(_env_var(f"page {page.name!r}", page.token_env, environ))
    for route_name, route in config.routes.items():
        for name in route.env_names:
            results.append(_env_var(f"route {route_name!r}", name, environ))
    return results


def _env_var(owner: str, name: str, environ: Mapping[str, str]) -> CheckResult:
    if (environ.get(name) or "").strip():
        return CheckResult(True, f"{owner}: env var {name} is set")
    return CheckResult(False, f"{owner}: env var {name} is missing")
