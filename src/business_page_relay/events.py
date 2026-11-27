"""The normalized event that every source produces and every route sends."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Attachment:
    """Something sent with a message that is not text."""

    kind: str  # image, video, audio, file, sticker, other
    url: str | None


@dataclass(frozen=True)
class Event:
    """One new message or comment, in a shape every route understands."""

    source: str  # messenger, comments, instagram_dm, instagram_comments
    page_id: str
    page_name: str
    event_id: str  # Meta's message or comment ID
    thread_id: str  # conversation ID or post ID
    sender_id: str
    sender_name: str
    text: str | None
    attachments: tuple[Attachment, ...]
    created_time: datetime  # must be timezone-aware
    link: str  # where to reply

    def __post_init__(self) -> None:
        if self.created_time.tzinfo is None or self.created_time.utcoffset() is None:
            raise ValueError("created_time must be timezone-aware")
        if not isinstance(self.attachments, tuple):
            normalized: Sequence[Attachment] = tuple(self.attachments)
            object.__setattr__(self, "attachments", normalized)

    @property
    def key(self) -> str:
        """Stable identity used by the seen-store."""
        return f"{self.source}:{self.event_id}"


def inbox_link(page_id: str) -> str:
    """Business Suite link that opens the Page's inbox."""
    return f"https://business.facebook.com/latest/inbox/all?asset_id={page_id}"
