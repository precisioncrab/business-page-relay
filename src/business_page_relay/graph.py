"""A small Graph API client: authenticated GET, and typed errors.

The token travels in the ``Authorization`` header and never in the URL, so a
request URL that ends up in a log or an exception cannot carry it. There are no
retries here: the run loop in a later chunk backs off instead.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

GRAPH_BASE = "https://graph.facebook.com"
REQUEST_TIMEOUT = 20.0
MESSAGE_CUT = 200

# Meta's documented error codes, grouped by what the caller can do about them.
_AUTH_CODES = frozenset({190, 102})
_PERMISSION_CODES = frozenset({10})
_RATE_LIMIT_CODES = frozenset({4, 17, 32, 613}) | frozenset(range(80001, 80010))


class GraphError(Exception):
    """A Graph API call failed.

    ``code``, ``subcode`` and ``status`` are whatever Meta reported, or None.
    The message never contains the token.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.status = status


class GraphAuthError(GraphError):
    """The token expired, was revoked, or the password changed (code 190, 102)."""


class GraphPermissionError(GraphError):
    """The app or the token lacks a permission (code 10, or 200 to 299)."""


class GraphRateLimitError(GraphError):
    """Meta asked us to slow down (code 4, 17, 32, 613, or 80001 to 80009)."""


class GraphTransientError(GraphError):
    """A failure worth retrying later: a timeout, a 5xx, an unreadable body."""


def _as_int(value: Any) -> int | None:
    """Meta sometimes sends a number as a string; accept both."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    """The body as a JSON object, or None when it is anything else."""
    try:
        body: Any = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _error_field(response: httpx.Response) -> dict[str, Any] | None:
    """The ``error`` object of a Graph error body, or None."""
    body = _json_object(response)
    if body is None:
        return None
    error = body.get("error")
    return error if isinstance(error, dict) else None


def _error_class(code: int | None) -> type[GraphError]:
    if code is not None:
        if code in _AUTH_CODES:
            return GraphAuthError
        if code in _PERMISSION_CODES or 200 <= code <= 299:
            return GraphPermissionError
        if code in _RATE_LIMIT_CODES:
            return GraphRateLimitError
    return GraphError


def _error_from(status: int, error: Mapping[str, Any]) -> GraphError:
    code = _as_int(error.get("code"))
    subcode = _as_int(error.get("error_subcode"))
    kind = error.get("type")
    message = str(error.get("message") or "")
    trace_id = error.get("fbtrace_id")
    text = (
        f"graph {status} code {code} subcode {subcode} {kind}:"
        f" {message[:MESSAGE_CUT]} (fbtrace {trace_id})"
    )
    return _error_class(code)(text, code=code, subcode=subcode, status=status)


class GraphClient:
    """GET requests against one pinned Graph API version."""

    def __init__(self, version: str, client: httpx.AsyncClient) -> None:
        self._version = version.strip().strip("/")
        self._client = client

    @property
    def version(self) -> str:
        return self._version

    async def get(
        self,
        path: str,
        token: str,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Read one Graph object or edge and return the decoded JSON object.

        Raises a :class:`GraphError` subclass for every failure, including
        transport errors, always ``from None`` so no httpx text (which can hold
        the URL) reaches the traceback.
        """
        url = f"{GRAPH_BASE}/{self._version}/{path.lstrip('/')}"
        try:
            response = await self._client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                params=None if params is None else dict(params),
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise GraphTransientError(
                f"graph request failed ({exc.__class__.__name__})"
            ) from None
        return _decode(response)


def _decode(response: httpx.Response) -> dict[str, Any]:
    status = response.status_code
    error = _error_field(response)
    if error is not None:
        raise _error_from(status, error) from None

    if 200 <= status < 300:
        body = _json_object(response)
        if body is None:
            raise GraphTransientError(
                f"graph {status}: the response was not a JSON object", status=status
            ) from None
        return body

    if status >= 500:
        raise GraphTransientError(
            f"graph {status}: no Graph error body", status=status
        ) from None
    raise GraphError(f"graph {status}: no Graph error body", status=status) from None


__all__ = [
    "GRAPH_BASE",
    "GraphAuthError",
    "GraphClient",
    "GraphError",
    "GraphPermissionError",
    "GraphRateLimitError",
    "GraphTransientError",
]
