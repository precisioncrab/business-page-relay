"""Tests for the Graph API client.

No network: every request goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping

import httpx
import pytest

from business_page_relay.graph import (
    GRAPH_BASE,
    GraphAuthError,
    GraphClient,
    GraphError,
    GraphPermissionError,
    GraphRateLimitError,
    GraphTransientError,
)

PAGE_TOKEN = "PAGE-SECRET"
CONVERSATIONS = "100000000000001/conversations"


def async_get(
    handler: Callable[[httpx.Request], httpx.Response],
    params: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """One authenticated GET through a MockTransport."""

    async def go() -> dict[str, object]:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await GraphClient("v26.0", client).get(
                CONVERSATIONS, PAGE_TOKEN, params
            )

    return asyncio.run(go())


def graph_error(
    code: int, subcode: int | None = None, status: int = 400
) -> Callable[[httpx.Request], httpx.Response]:
    """A handler that answers with a Graph error body."""

    error: dict[str, object] = {
        "message": "Error validating access token: Session has expired.",
        "type": "OAuthException",
        "code": code,
        "fbtrace_id": "AbCdEf123",
    }
    if subcode is not None:
        error["error_subcode"] = subcode

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": error})

    return handler


def test_get_sends_the_token_in_the_header_only() -> None:
    """Test 1: pinned version in the path, token in the header, never the URL."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    body = async_get(handler, {"platform": "messenger", "limit": "25"})

    assert body == {"data": []}
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.scheme == "https"
    assert f"{request.url.host}{request.url.path}" == (
        f"graph.facebook.com/v26.0/{CONVERSATIONS}"
    )
    assert request.url.path.startswith("/v26.0/")
    assert request.headers["authorization"] == f"Bearer {PAGE_TOKEN}"
    assert request.url.params["platform"] == "messenger"
    assert request.url.params["limit"] == "25"
    assert PAGE_TOKEN not in str(request.url)
    assert "access_token" not in str(request.url)
    assert GRAPH_BASE == "https://graph.facebook.com"


def test_expired_token_is_an_auth_error() -> None:
    """Test 2: code 190 subcode 463, with the code and trace id in the message."""
    with pytest.raises(GraphAuthError) as excinfo:
        async_get(graph_error(190, subcode=463))

    error = excinfo.value
    assert isinstance(error, GraphError)
    assert error.code == 190
    assert error.subcode == 463
    assert error.status == 400
    message = str(error)
    assert "190" in message
    assert "fbtrace" in message
    assert "AbCdEf123" in message
    assert PAGE_TOKEN not in message


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (200, GraphPermissionError),
        (10, GraphPermissionError),
        (613, GraphRateLimitError),
        (80006, GraphRateLimitError),
        (4, GraphRateLimitError),
        (32, GraphRateLimitError),
    ],
)
def test_error_codes_have_their_own_class(
    code: int, expected: type[GraphError]
) -> None:
    """Test 3a: permission and rate limit codes map to their classes."""
    with pytest.raises(expected) as excinfo:
        async_get(graph_error(code))

    assert excinfo.value.code == code
    assert type(excinfo.value) is expected


def test_unknown_code_is_a_plain_graph_error() -> None:
    """Test 3b: code 100 is not a subclass, so nothing may assume one."""
    with pytest.raises(GraphError) as excinfo:
        async_get(graph_error(100))

    assert type(excinfo.value) is GraphError
    assert excinfo.value.code == 100


def test_server_error_without_a_body_is_transient() -> None:
    """Test 4a: a 503 with HTML is worth retrying."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="<html>Service Unavailable</html>")

    with pytest.raises(GraphTransientError) as excinfo:
        async_get(handler)

    assert excinfo.value.status == 503
    assert PAGE_TOKEN not in str(excinfo.value)


def test_read_timeout_is_transient_and_chains_nothing() -> None:
    """Test 4b: a timeout is transient, and its text never chains through."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(GraphTransientError) as excinfo:
        async_get(handler)

    assert "ReadTimeout" in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True
    assert PAGE_TOKEN not in str(excinfo.value)


def test_non_object_json_is_transient() -> None:
    """A 200 that is not a JSON object cannot be read, so it is transient."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["not", "an", "object"])

    with pytest.raises(GraphTransientError) as excinfo:
        async_get(handler)

    assert excinfo.value.status == 200


def test_other_client_errors_are_plain() -> None:
    """A 404 without a Graph error body is a plain GraphError."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(GraphError) as excinfo:
        async_get(handler)

    assert type(excinfo.value) is GraphError
    assert excinfo.value.status == 404
