"""Read and prepare the reviewed shortlist's bodies in memory; nothing is stored or logged."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from mailbrief.domain.bodies import (
    MAX_ANALYSIS_CHARS,
    BodySource,
    BodyStatus,
    MessageBody,
    PreparedBody,
)
from mailbrief.domain.messages import RankedMessage
from mailbrief.infra.tasks import gather_or_cancel, guarded
from mailbrief.ports.errors import (
    MessageDiscardedError,
    MessageUnavailableError,
    ProviderResponseError,
)
from mailbrief.text.prepare import (
    looks_like_forward,
    normalize_text,
    trim_quoted_history,
    truncate_at_boundary,
)

DEFAULT_CONCURRENCY = 5


class BodyReader(Protocol):
    """The one provider capability this service needs; every EmailProvider satisfies it."""

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody: ...


def prepare_body(
    body: MessageBody, *, subject: str | None, limit: int = MAX_ANALYSIS_CHARS
) -> PreparedBody:
    """Tidy one extracted body, drop quoted history (never from forwards) and bound it."""
    text = normalize_text(body.text)
    trimmed, removed = trim_quoted_history(text, is_forward=looks_like_forward(subject))
    bounded, cut = truncate_at_boundary(trimmed, limit)
    if bounded:
        status = BodyStatus.READY
    elif body.unreadable_parts:
        # Text parts existed but couldn't be read: that is a failure, not an empty email.
        status = BodyStatus.FAILED
    else:
        status = BodyStatus.EMPTY
    return PreparedBody(
        provider_message_id=body.provider_message_id,
        provider_revision=body.provider_revision,
        labels_known=body.labels_known,
        label_fingerprint=body.label_fingerprint,
        extraction_complete=bool(bounded)
        and not body.extraction_truncated
        and not body.unreadable_parts,
        status=status,
        text=bounded,
        source=body.source if bounded else BodySource.NONE,
        original_chars=len(body.text),
        quoted_history_removed=removed,
        truncated=cut or body.extraction_truncated,
        attachments_skipped=body.attachments_skipped,
        unreadable_parts=body.unreadable_parts,
    )


class BodyService:
    """Fetch and prepare the reviewed shortlist with bounded concurrency."""

    def __init__(
        self,
        provider: BodyReader,
        *,
        limit: int = MAX_ANALYSIS_CHARS,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        if not 1 <= limit <= MAX_ANALYSIS_CHARS:
            raise ValueError("The body limit must be between 1 and MAX_ANALYSIS_CHARS.")
        if concurrency < 1:
            raise ValueError("Concurrency must be at least 1.")
        self._provider = provider
        self._limit = limit
        self._slots = asyncio.Semaphore(concurrency)

    @property
    def limit(self) -> int:
        """The most prepared body characters kept per message."""
        return self._limit

    async def prepare(
        self,
        shortlist: Sequence[RankedMessage],
        *,
        allowed: Callable[[], Awaitable[bool]] | None = None,
        cancel: asyncio.Event | None = None,
    ) -> tuple[PreparedBody, ...]:
        """Prepared bodies in shortlist order.

        A deleted message becomes "unavailable" and an unreadable one "failed". Sign-in,
        permission and rate-limit errors stop the whole batch, and cancelling the caller
        cancels every fetch still in flight.
        """
        return tuple(
            await gather_or_cancel(self._prepare_one(item, allowed, cancel) for item in shortlist)
        )

    async def _prepare_one(
        self,
        item: RankedMessage,
        allowed: Callable[[], Awaitable[bool]] | None,
        cancel: asyncio.Event | None,
    ) -> PreparedBody:
        message_id = item.message.provider_message_id
        async with self._slots:
            try:
                body = await guarded(
                    lambda: self._provider.fetch_message_body(message_id),
                    allowed=allowed,
                    cancel=cancel,
                )
            except MessageUnavailableError as exc:
                return PreparedBody(
                    provider_message_id=message_id,
                    status=BodyStatus.UNAVAILABLE,
                    discarded=isinstance(exc, MessageDiscardedError)
                    and exc.account_id == item.message.provider_account_id,
                )
            except ProviderResponseError:
                return PreparedBody(provider_message_id=message_id, status=BodyStatus.FAILED)
        if body.provider_message_id != message_id or (
            body.provider_account_id is not None
            and body.provider_account_id != item.message.provider_account_id
        ):
            return PreparedBody(provider_message_id=message_id, status=BodyStatus.FAILED)
        return prepare_body(body, subject=item.message.subject, limit=self._limit)
