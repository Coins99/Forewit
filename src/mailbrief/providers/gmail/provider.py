"""Gmail Inbox pagination, bounded metadata retrieval, thread metadata and shortlisted body
reading."""

import asyncio
import math
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Protocol

from mailbrief.domain.bodies import MessageBody
from mailbrief.domain.common import normalize_utc
from mailbrief.domain.inbox import MailboxPage
from mailbrief.domain.messages import AccountIdentity, MessagePage, NormalizedMessage, ProviderKind
from mailbrief.infra.tasks import gather_or_cancel
from mailbrief.ports.errors import (
    AuthenticationRequiredError,
    MessageDiscardedError,
    MessageUnavailableError,
    ProviderResponseError,
)
from mailbrief.ports.threads import ThreadSnapshot
from mailbrief.providers.gmail.body import extract_body
from mailbrief.providers.gmail.client import GmailClient, message_id
from mailbrief.providers.gmail.errors import response_error
from mailbrief.providers.gmail.mapper import label_fingerprint, map_metadata, provider_revision

# A tracked thread never counts drafts, trashed or spam messages (ADR 0015).
_IGNORED_LABELS = frozenset({"DRAFT", "TRASH", "SPAM"})
# Mail the owner or Gmail threw away: forgotten by the cache, and its body is never read.
_DISCARDED_LABELS = frozenset({"TRASH", "SPAM"})


def _labels(item: dict[str, object]) -> frozenset[str]:
    labels = item.get("labelIds", [])
    if not isinstance(labels, list):
        return frozenset()
    return frozenset(label for label in labels if isinstance(label, str))


class GmailSession(Protocol):
    async def connect(self, *, silent_only: bool = False) -> AccountIdentity: ...

    async def disconnect(self) -> None: ...


class GmailProvider:
    def __init__(
        self, auth: GmailSession, client: GmailClient, *, silent_only: bool = False
    ) -> None:
        self._auth = auth
        self._client = client
        self._silent_only = silent_only
        self._account: AccountIdentity | None = None
        self._slots = asyncio.Semaphore(5)

    @property
    def calendar_allowed(self) -> bool:
        """Whether the sign-in also allows Google Calendar (ADR 0019); False for sessions that
        don't say."""
        return bool(getattr(self._auth, "calendar_allowed", False))

    @property
    def provider_kind(self) -> ProviderKind:
        return ProviderKind.GMAIL

    async def connect(self) -> AccountIdentity:
        self._account = await self._auth.connect(silent_only=self._silent_only)
        return self._account

    async def current_account(self) -> AccountIdentity | None:
        return self._account

    async def disconnect(self) -> None:
        self._account = None
        await self._auth.disconnect()

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
        """Readable text of one shortlisted message; attachments are never downloaded.

        A message in Trash or Spam is unavailable: its text is never extracted.
        """
        identifier = message_id(provider_message_id)
        account = self._account
        async with self._slots:
            raw = await self._client.message(identifier)
            if raw is None:
                raise MessageUnavailableError("The Gmail message is no longer available.")
            fingerprint = label_fingerprint(raw.get("labelIds"))
            if raw.get("id") != identifier or fingerprint is None:
                raise response_error("Gmail did not confirm message identity and labels.")

            def require_same_account() -> None:
                if account is not self._account:
                    raise AuthenticationRequiredError("The connected Gmail account changed.")

            async def fetch_part(attachment: str) -> dict[str, object] | None:
                require_same_account()
                return await self._client.part_data(identifier, attachment)

            require_same_account()
            labels = _labels(raw)
            if account is not None and _DISCARDED_LABELS & labels:
                raise MessageDiscardedError(account.provider_account_id)
            if _IGNORED_LABELS & labels:
                raise MessageUnavailableError("The Gmail message is a draft or in Trash or Spam.")
            body = await extract_body(raw, identifier, fetch_part)
            require_same_account()
            return body.model_copy(
                update={
                    "provider_account_id": account.provider_account_id if account else None,
                    "provider_revision": provider_revision(raw),
                    "labels_known": True,
                    "label_fingerprint": fingerprint,
                }
            )

    async def fetch_thread(
        self, provider_thread_id: str, *, review_reply: bool = False
    ) -> ThreadSnapshot:
        """A thread's message metadata, oldest first; never bodies or attachments.

        Drafts, trash and spam are skipped, as are items from another thread and items that
        can't be mapped: one bad message never fails the thread. The IDs of the thread's
        messages in Trash or Spam are returned beside them. No Inbox or date filtering
        happens here. A thread that no longer exists raises MessageUnavailableError.
        """
        if self._account is None:
            raise AuthenticationRequiredError("Connect Gmail before reading threads.")
        identifier = message_id(provider_thread_id)
        account = self._account
        async with self._slots:
            raw = (
                await self._client.thread(identifier, review_reply=True)
                if review_reply
                else await self._client.thread(identifier)
            )
        if account is not self._account:
            raise AuthenticationRequiredError("The connected Gmail account changed.")
        if raw is None:
            raise MessageUnavailableError("The Gmail thread is no longer available.")
        items = raw.get("messages", [])
        if not isinstance(items, list) or raw.get("id", identifier) != identifier:
            raise response_error("Gmail returned an invalid thread.")
        messages: list[NormalizedMessage] = []
        discarded: set[str] = set()
        observed: set[str] = set()
        complete = "messages" in raw
        for item in items:
            if not isinstance(item, dict) or item.get("threadId") != identifier:
                complete = False
                continue
            try:
                found = message_id(item.get("id"))
            except ProviderResponseError:
                complete = False
                continue
            if found in observed or label_fingerprint(item.get("labelIds")) is None:
                complete = False
                discarded.discard(found)
                continue
            observed.add(found)
            labels = _labels(item)
            if _DISCARDED_LABELS & labels:
                discarded.add(found)
            if _IGNORED_LABELS & labels:
                continue
            try:
                messages.append(map_metadata(item, account, review_reply=review_reply))
            except ProviderResponseError:
                complete = False
                continue
        return ThreadSnapshot(
            messages=tuple(
                sorted(messages, key=lambda item: (item.received_at_utc, item.provider_message_id))
            ),
            discarded_ids=frozenset(discarded),
            complete=complete,
        )

    async def iter_message_pages(
        self,
        *,
        range_start_utc: datetime,
        range_end_utc: datetime,
        continuation: str | None = None,
    ) -> AsyncIterator[MessagePage]:
        if self._account is None:
            raise AuthenticationRequiredError("Connect Gmail before synchronizing.")
        start, end = normalize_utc(range_start_utc), normalize_utc(range_end_utc)
        if end <= start:
            raise ValueError("The Gmail time window must have a positive duration.")
        query = f"after:{math.floor(start.timestamp()) - 1} before:{math.ceil(end.timestamp()) + 1}"
        async for page in self._iter_pages(query, continuation, start, end):
            yield page

    async def iter_inbox_pages(self, continuation: str | None = None) -> AsyncIterator[MessagePage]:
        """List only Inbox metadata, with no received-date restriction."""
        async for page in self._iter_pages("", continuation):
            yield page

    async def fetch_mailbox_page(
        self, *, continuation: str | None = None, page_size: int = 50, query: str = ""
    ) -> MailboxPage:
        """Read exactly one bounded provider page; never fill gaps with another page."""
        if self._account is None:
            raise AuthenticationRequiredError("Connect Gmail before reading mail.")
        if not 1 <= page_size <= 100:
            raise ValueError("Invalid mailbox page size.")
        if continuation is not None and (not continuation or len(continuation) > 4096):
            raise response_error("Invalid Gmail continuation token.")
        account = self._account
        page = await self._client.list_messages(
            query, continuation, max_results=page_size, inbox_only=not query
        )
        raw_ids = page.get("messages", [])
        token = page.get("nextPageToken")
        if (
            not isinstance(raw_ids, list)
            or len(raw_ids) > page_size
            or (
                token is not None
                and (
                    not isinstance(token, str)
                    or not token
                    or len(token) > 4096
                    or token == continuation
                )
            )
        ):
            raise response_error("Gmail returned an invalid mailbox page.")
        identifiers: list[str] = []
        for item in raw_ids:
            if not isinstance(item, dict):
                raise response_error("Gmail returned an invalid message list.")
            identifier = message_id(item.get("id"))
            if identifier not in identifiers:
                identifiers.append(identifier)

        async def fetch(identifier: str) -> NormalizedMessage | str | ProviderResponseError:
            async with self._slots:
                try:
                    raw = await self._client.metadata(identifier)
                    if raw is None:
                        return identifier
                    if raw.get("id") != identifier:
                        raise response_error("Gmail returned mismatched message metadata.")
                    if _DISCARDED_LABELS & _labels(raw):
                        return identifier
                    message = map_metadata(raw, account)
                    if message.provider_message_id != identifier:
                        raise response_error("Gmail returned mismatched message metadata.")
                    return message
                except ProviderResponseError as exc:
                    return exc

        results = await gather_or_cancel(fetch(identifier) for identifier in identifiers)
        return MailboxPage(
            messages=tuple(item for item in results if isinstance(item, NormalizedMessage)),
            continuation=token,
            attempted=len(identifiers),
            failed=sum(isinstance(item, ProviderResponseError) for item in results),
            discarded_ids=frozenset(item for item in results if isinstance(item, str)),
        )

    async def _iter_pages(
        self,
        query: str,
        continuation: str | None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> AsyncIterator[MessagePage]:
        if self._account is None:
            raise AuthenticationRequiredError("Connect Gmail before synchronizing.")
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        token: str | None = None
        if continuation is not None:
            if not continuation or len(continuation) > 4096:
                raise response_error("Invalid Gmail continuation token.")
            seen_tokens.add(continuation)
            token = continuation
        number = 0
        account = self._account

        async def fetch(identifier: str) -> NormalizedMessage | str | None | ProviderResponseError:
            async with self._slots:
                try:
                    raw = await self._client.metadata(identifier)
                    if raw is None:
                        return None  # Mail deleted between list and get.
                    if (
                        raw.get("id") != identifier
                        or label_fingerprint(raw.get("labelIds")) is None
                    ):
                        raise response_error("Gmail did not confirm message identity and labels.")
                    labels = _labels(raw)
                    if _DISCARDED_LABELS & labels:
                        return identifier
                    if _IGNORED_LABELS & labels:
                        return None
                    message = map_metadata(raw, account)
                    if message.provider_message_id != identifier:
                        raise response_error("Gmail returned mismatched message metadata.")
                    if not message.is_in_inbox:
                        return None
                    if (
                        start is not None
                        and end is not None
                        and not start <= message.received_at_utc < end
                    ):
                        return None
                    return message
                except ProviderResponseError as exc:
                    return exc  # Preserve other successful items, but prohibit reconciliation.

        while True:
            page = await self._client.list_messages(query, token)
            raw_ids = page.get("messages", [])
            next_token = page.get("nextPageToken")
            if (
                not isinstance(raw_ids, list)
                or len(raw_ids) > 500
                or (
                    next_token is not None
                    and (
                        not isinstance(next_token, str) or not next_token or len(next_token) > 4096
                    )
                )
            ):
                raise response_error("Gmail returned an invalid message page.")
            identifiers: list[str] = []
            for item in raw_ids:
                if not isinstance(item, dict):
                    raise response_error("Gmail returned an invalid message list.")
                identifier = message_id(item.get("id"))
                if identifier not in seen_ids:
                    seen_ids.add(identifier)
                    identifiers.append(identifier)
            results = await gather_or_cancel(fetch(identifier) for identifier in identifiers)
            if account is not self._account:
                raise AuthenticationRequiredError("The connected Gmail account changed.")
            discarded = frozenset(item for item in results if isinstance(item, str))
            number += 1
            yield MessagePage(
                page_number=number,
                messages=tuple(item for item in results if isinstance(item, NormalizedMessage)),
                discarded_ids=discarded,
                discarded_account_id=account.provider_account_id if discarded else None,
                failed_message_count=sum(
                    isinstance(item, ProviderResponseError) for item in results
                ),
                continuation=next_token,
            )
            if next_token is None:
                break
            if next_token in seen_tokens:
                raise response_error("Gmail repeated a pagination token; retry synchronization.")
            seen_tokens.add(next_token)
            token = next_token
