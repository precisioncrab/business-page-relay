"""Discord webhook route: message formatting and delivery.

The webhook URL holds a secret token, so nothing here ever logs it or puts it
in an exception message.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from business_page_relay.events import Attachment, Event
from business_page_relay.routes import RouteError

DISCORD_LIMIT = 2000
REQUEST_TIMEOUT = 10.0
MAX_RETRY_WAIT = 60.0
RETRY_AFTER_FALLBACK = 1.0
SENDER_LIMIT = 100
USERNAME_LIMIT = 80
ALERT_USERNAME = "Page Relay"
# Discord rejects webhook usernames containing these.
_RESERVED_NAMES = ("discord", "clyde")
ALERT_HEADER = "**Business Page Relay** · alert"
CUT_MARKER = " … (cut, open the inbox for the rest)"

SOURCE_LABELS = {
    "messenger": "Messenger",
    "comments": "Comment",
    "instagram_dm": "Instagram DM",
    "instagram_comments": "Instagram comment",
}

ATTACHMENT_LABELS = {
    "image": "photo",
    "video": "video",
    "audio": "voice message",
    "file": "file",
    "sticker": "sticker",
    "other": "attachment",
}

_MARKDOWN_CHARS = "\\*_~`|>#-[]"
_MARKDOWN_RE = re.compile(
    r"(?<!\S)(https?://\S+)|([" + re.escape(_MARKDOWN_CHARS) + r"])"
)
# A 4xx that refuses this payload for good, as opposed to a broken route.
_MESSAGE_STATUSES = frozenset({400, 413})


def escape_markdown(text: str) -> str:
    """Put a backslash before each Discord markdown character in ``text``.

    Runs of non-space characters that start with ``http://`` or ``https://``
    are copied unchanged, so links keep working and images can still preview.
    """

    def replace(match: re.Match[str]) -> str:
        url = match.group(1)
        if url is not None:
            return url
        return "\\" + match.group(2)

    return _MARKDOWN_RE.sub(replace, text)


def discord_len(text: str) -> int:
    """Length as Discord may count it: UTF-16 code units.

    An emoji outside the Basic Multilingual Plane counts as two. Measuring this
    way is never shorter than ``len()``, so the 2000 limit holds either way.
    """
    return len(text.encode("utf-16-le")) // 2


def _source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


def _attachment_label(kind: str) -> str:
    """Lower-case attachment name, for "sent a photo"."""
    return ATTACHMENT_LABELS.get(kind, ATTACHMENT_LABELS["other"])


def _attachment_prefix(kind: str) -> str:
    """Attachment name as a line label, for "Photo: https://..."; capitalized."""
    label = _attachment_label(kind)
    return label[:1].upper() + label[1:]


def _attachment_line(attachment: Attachment) -> str:
    label = _attachment_prefix(attachment.kind)
    if attachment.url is None:
        return f"{label} (no link)"
    return f"{label}: {attachment.url}"


def _body_without_text(attachments: tuple[Attachment, ...]) -> str:
    if not attachments:
        return "(empty message)"
    if len(attachments) == 1:
        return f"sent a {_attachment_label(attachments[0].kind)}"
    return f"sent {len(attachments)} attachments"


def _escape_prefix(raw: str, budget: int) -> str:
    """The longest prefix of ``raw`` whose escaped form fits ``budget`` chars.

    The prefix is escaped as a whole after each cut, so no backslash is ever
    separated from the character it escapes.
    """
    if budget <= 0:
        return ""
    candidate = raw
    while True:
        escaped = escape_markdown(candidate)
        if discord_len(escaped) <= budget:
            return escaped
        overflow = discord_len(escaped) - budget
        candidate = candidate[: max(0, len(candidate) - overflow)]


def _marker_body(raw: str, budget: int) -> str:
    cut = _escape_prefix(raw, budget)
    if not cut:
        return CUT_MARKER.lstrip()
    return cut + CUT_MARKER


def _drop_attachment_lines(
    compose: Callable[[str, list[str]], str],
    body: str,
    attachment_lines: list[str],
) -> str:
    """Drop attachment lines from the end until the message fits the limit."""
    kept = list(attachment_lines)
    dropped = 0
    while True:
        extra = [f"+{dropped} more attachments"] if dropped else []
        message = compose(body, [*kept, *extra])
        if discord_len(message) <= DISCORD_LIMIT or not kept:
            return message
        kept.pop()
        dropped += 1


def format_event(event: Event) -> str:
    """One Event as one Discord message of at most ``DISCORD_LIMIT`` characters."""
    header = f"**{escape_markdown(event.page_name)}** · {_source_label(event.source)}"
    sender = f"**{escape_markdown(event.sender_name[:SENDER_LIMIT])}:** "
    footer = f"Open inbox: <{event.link}>"
    attachment_lines = [_attachment_line(item) for item in event.attachments]

    has_text = bool(event.text and event.text.strip())
    raw_text = event.text if has_text else None
    if raw_text is not None:
        body = escape_markdown(raw_text)
    else:
        body = _body_without_text(event.attachments)

    def compose(body_text: str, lines: list[str]) -> str:
        return "\n".join([header, sender + body_text, *lines, footer])

    message = compose(body, attachment_lines)
    if discord_len(message) <= DISCORD_LIMIT:
        return message

    if raw_text is not None:
        # Cut the customer's text first; lines 1 and 4 always stay whole.
        fixed = discord_len(compose("", attachment_lines))
        budget = DISCORD_LIMIT - fixed - discord_len(CUT_MARKER)
        body = _marker_body(raw_text, budget)
        message = compose(body, attachment_lines)
        if discord_len(message) <= DISCORD_LIMIT:
            return message

    return _drop_attachment_lines(compose, body, attachment_lines)


def format_alert(text: str) -> str:
    """One health alert as one Discord message, cut the same way as events."""
    escaped = escape_markdown(text)
    message = f"{ALERT_HEADER}\n{escaped}"
    if discord_len(message) <= DISCORD_LIMIT:
        return message
    budget = (
        DISCORD_LIMIT - discord_len(ALERT_HEADER) - 1 - discord_len(CUT_MARKER)
    )
    return f"{ALERT_HEADER}\n{_marker_body(text, budget)}"


def _username_for(page_name: str) -> str:
    """Discord's webhook username: the Page name, within Discord's rules."""
    candidate = page_name[:USERNAME_LIMIT]
    lowered = candidate.lower()
    if not candidate.strip() or any(word in lowered for word in _RESERVED_NAMES):
        return ALERT_USERNAME
    return candidate


def _backoff_seconds(attempt: int) -> float:
    """Waits before the next try: 1 second, then 2."""
    return float(2 ** (attempt - 1))


def _kind_for_status(status: int) -> str:
    """What a 4xx answer means: a bad message, or a broken route.

    400 and 413 mean Discord refused this one payload, so sending it again can
    never work. Every other 4xx (401, 403, 404, and the rest) means the webhook
    itself is wrong or gone, which a person has to fix.
    """
    return "message" if status in _MESSAGE_STATUSES else "route"


def _retry_after(response: httpx.Response) -> float:
    """Seconds Discord asked us to wait, from the body or the retry header."""
    try:
        body: Any = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        value = body.get("retry_after")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    header = response.headers.get("Retry-After")
    if header is not None:
        try:
            return float(header)
        except ValueError:
            pass
    return RETRY_AFTER_FALLBACK


class DiscordWebhook:
    """Posts one message per Event into a Discord channel webhook."""

    def __init__(
        self,
        name: str,
        webhook_url: str,
        client: httpx.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_attempts: int = 3,
    ) -> None:
        self.name = name
        self._webhook_url = webhook_url
        self._client = client
        self._sleep = sleep
        self._max_attempts = max(1, max_attempts)

    async def send(self, event: Event) -> None:
        """Deliver one Event. Raise RouteError when it cannot be delivered."""
        await self._post(format_event(event), _username_for(event.page_name))

    async def send_alert(self, text: str) -> None:
        """Deliver a health alert. Raise RouteError when it cannot be delivered."""
        await self._post(format_alert(text), ALERT_USERNAME)

    async def _post(self, content: str, username: str) -> None:
        payload = {
            "content": content,
            "username": username,
            # Customer text may contain @everyone or @here; never let it ping.
            "allowed_mentions": {"parse": []},
        }
        # Merge, not "?wait=true" glued on: a webhook URL may already carry a
        # query, for example ?thread_id= for a forum thread.
        url = httpx.URL(self._webhook_url).copy_merge_params({"wait": "true"})

        for attempt in range(1, self._max_attempts + 1):
            last = attempt == self._max_attempts
            try:
                response = await self._client.post(
                    url,
                    json=payload,
                    timeout=REQUEST_TIMEOUT,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # The request never reached Discord, so a retry cannot double post.
                if last:
                    raise RouteError(
                        f"route {self.name!r}: connection failed"
                        f" after {attempt} attempts",
                        kind="temporary",
                    ) from None
                await self._sleep(_backoff_seconds(attempt))
                continue
            except httpx.HTTPError as exc:
                # A read timeout may mean Discord posted it already; retrying
                # could post the message twice, so fail instead.
                raise RouteError(
                    f"route {self.name!r}: request failed ({exc.__class__.__name__})",
                    kind="temporary",
                ) from None

            if 200 <= response.status_code < 300:
                return

            if response.status_code == 429:
                wait = _retry_after(response)
                if wait > MAX_RETRY_WAIT:
                    raise RouteError(
                        f"route {self.name!r}: Discord asked to wait"
                        f" {wait:g} s (HTTP 429)",
                        kind="temporary",
                    ) from None
                if last:
                    raise RouteError(
                        f"route {self.name!r}: still rate limited"
                        f" after {attempt} attempts (HTTP 429)",
                        kind="temporary",
                    ) from None
                await self._sleep(wait)
                continue

            if 500 <= response.status_code < 600:
                if last:
                    raise RouteError(
                        f"route {self.name!r}: Discord answered"
                        f" HTTP {response.status_code} after {attempt} attempts",
                        kind="temporary",
                    ) from None
                await self._sleep(_backoff_seconds(attempt))
                continue

            # Any other 4xx means a bad payload or a deleted webhook: no retry.
            raise RouteError(
                f"route {self.name!r}: Discord answered HTTP {response.status_code}",
                kind=_kind_for_status(response.status_code),
            ) from None

        raise RouteError(
            f"route {self.name!r}: out of attempts", kind="temporary"
        ) from None


__all__ = [
    "DiscordWebhook",
    "discord_len",
    "escape_markdown",
    "format_alert",
    "format_event",
]

