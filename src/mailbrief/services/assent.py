"""Explicit, local-only review of a direct deadline question and affirmative reply.

A short preview is a candidate, never proof. Only complete, matching message bodies
and an unambiguous reply edge can certify the pair. No proposal or task is written.
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.bodies import BodySource, MessageBody
from mailbrief.domain.evidence import Citation
from mailbrief.domain.messages import (
    AccountIdentity,
    NormalizedMessage,
    ProviderKind,
    is_own_message,
    own_addresses,
)
from mailbrief.domain.preferences import sender_excluded
from mailbrief.ports.threads import ThreadSnapshot
from mailbrief.services.preferences import PreferencesService, PreferencesUnavailableError
from mailbrief.services.writes import committed
from mailbrief.storage.proposals import ProposalRepository
from mailbrief.storage.reply_evidence import (
    Pair,
    clear_review,
    latest_pair,
    save_review,
    support,
    verified,
)
from mailbrief.storage.thread_state import reply_version, set_coverage

_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_QUESTION = re.compile(
    r"(?:Can|Could) (?:we|I|you) (?:move|reschedule) (?:just )?(?:the )?"
    r"(?P<object>[\w-]+(?: [\w-]+){0,6}?) (?:deadline )?to "
    r"(?P<when>(?P<month>[a-z]+) (?P<day>\d{1,2}), (?P<year>20\d{2}))\?",
    re.I | re.ASCII,
)
_UNSAFE = re.compile(
    r"\b(?:or|and|not|no|if|unless|except|ignore|never|instead|cancel|without|but|maybe|only)\b",
    re.I,
)
_YES = re.compile(r"Yes,? (agreed|confirmed|approved)[.!]?", re.I | re.ASCII)


class ReviewReader(Protocol):
    async def current_account(self) -> AccountIdentity | None: ...

    async def fetch_thread(
        self, provider_thread_id: str, *, review_reply: bool = False
    ) -> ThreadSnapshot: ...

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody: ...


@dataclass(frozen=True, slots=True)
class ConfirmedDeadline:
    deadline_date: date
    revision: int
    question: Citation
    reply: Citation


def _citation(message: NormalizedMessage, thread: str, *excerpts: str) -> Citation:
    return Citation(
        message.provider_message_id,
        thread,
        message.received_at_utc,
        excerpts,
        str(message.web_link),
    )


def _interpret(pair: Pair) -> ConfirmedDeadline | None:
    question = _QUESTION.fullmatch(pair.question.body_preview)
    answer = _YES.fullmatch(pair.reply.body_preview)
    if not question or not answer or _UNSAFE.search(question["object"]):
        return None
    obj, when = question["object"], question["when"]
    if (
        len(obj) + len(when) > 160
        or 5 * (len(obj) + len(when)) >= 4 * len(question[0])
        or 5 * len(answer[1]) >= 4 * len(answer[0])
    ):
        return None
    try:
        month = _MONTHS.index(question["month"].casefold()) + 1
        day = date(int(question["year"]), month, int(question["day"]))
    except ValueError:
        return None
    # Here the request grammar has already consumed the verb and articles.
    # Do not drop noun modifiers such as "old", "new", or "review".
    phrase = re.compile(r"(?<![\w-])" + re.escape(obj) + r"(?![\w-])", re.I)
    if {key for key, title in pair.tasks if phrase.search(title)} != {pair.action_id}:
        return None
    return ConfirmedDeadline(
        day,
        pair.revision,
        _citation(pair.question, pair.thread_id, obj, when),
        _citation(pair.reply, pair.thread_id, answer[1]),
    )


async def _eligible(session: AsyncSession, account_id: str, task_id: str) -> Pair | None:
    try:
        prefs = await PreferencesService(session).get()
        pair = await latest_pair(session, account_id, task_id, prefs)
    except (PreferencesUnavailableError, ValueError):
        return None
    if pair is None:
        return None
    question, reply = pair.question, pair.reply
    if (
        not question.is_sent
        or question.sender.address.casefold() not in pair.mine
        or not question.internet_message_id
        or is_own_message(reply, pair.mine)
        or reply.sender.address == "unknown@invalid"
        or len(question.to_recipients) != 1
        or question.to_recipients[0].address.casefold() != reply.sender.address.casefold()
        or sender_excluded(question.sender.address, prefs.excluded_senders)
        or sender_excluded(reply.sender.address, prefs.excluded_senders)
    ):
        return None
    return pair


def _linked(
    pair: Pair, snapshot: ThreadSnapshot
) -> tuple[NormalizedMessage, NormalizedMessage] | None:
    items = snapshot.messages
    if (
        not snapshot.complete
        or len(items) < 2
        or any(
            item.provider is not ProviderKind.GMAIL
            or item.provider_account_id != pair.question.provider_account_id
            or item.conversation_id != pair.thread_id
            or item.provider_message_id in snapshot.discarded_ids
            for item in items
        )
    ):
        return None
    question, reply = items[-2:]
    if (
        support(pair.question) != support(question)
        or support(pair.reply) != support(reply)
        or not reply_version(question)
        or not reply_version(reply)
        or reply.direct_parent_id != question.internet_message_id
        or any(
            m.internet_message_id == reply.direct_parent_id
            or m.received_at_utc >= question.received_at_utc
            for m in items[:-2]
        )
        or reply.internet_message_id == reply.direct_parent_id
    ):
        return None
    return question, reply


def _complete(message: NormalizedMessage, body: MessageBody) -> bool:
    """A whole, untrimmed response. No quoted history, extra clause or partial MIME."""
    return (
        body.provider_message_id == message.provider_message_id
        and body.provider_account_id == message.provider_account_id
        and body.provider_revision == message.provider_revision
        and body.labels_known
        and body.label_fingerprint == message.label_fingerprint
        and body.source is BodySource.PLAIN
        and body.single_plain_part
        and not body.unreadable_parts
        and not body.extraction_truncated
        and not body.attachments_skipped
        and body.text == message.body_preview
    )


async def forget_review(session: AsyncSession, task_id: str) -> None:
    await committed(session, clear_review(session, task_id))


async def verify_reply(
    session: AsyncSession, reader: ReviewReader, *, task_id: str, approved: bool
) -> ConfirmedDeadline | None:
    """User-initiated review. A failed refresh never leaves an older pair certified."""
    if not approved:
        return None
    account = await reader.current_account()
    if account is None or account.provider is not ProviderKind.GMAIL:
        return None
    key = account.provider_account_id
    pair = await _eligible(session, key, task_id)
    if pair is None:
        return None
    await forget_review(session, task_id)
    current_addresses = own_addresses(account.email_address, account.account_addresses)
    if account.email_address.casefold() not in pair.mine or is_own_message(
        pair.reply, current_addresses
    ):
        return None
    result = _interpret(pair)
    if result is None:
        return None

    async def current() -> bool:
        return (
            await reader.current_account() == account
            and await _eligible(session, key, task_id) == pair
        )

    async def snapshot() -> tuple[NormalizedMessage, NormalizedMessage] | None:
        fresh = await reader.fetch_thread(pair.thread_id, review_reply=True)
        if fresh.discarded_ids & pair.source_ids:
            # Do not delete offline mail during review. The next sync reconciles
            # the explicit removal. Until then no proposal or receipt is trusted.
            if await current():
                await committed(
                    session,
                    set_coverage(session, pair.account_id, [pair.thread_id], complete=False),
                )
            return None
        return _linked(pair, fresh)

    messages = await snapshot()
    if messages is None:
        return None
    for message in messages:
        if not await current():
            return None
        body = await reader.fetch_message_body(message.provider_message_id)
        if not _complete(message, body):
            return None
    if not await current() or await snapshot() != messages:
        return None

    async def save() -> ConfirmedDeadline | None:
        await ProposalRepository(session).serialize()
        if not await current():
            return None
        await save_review(session, pair, (reply_version(messages[0]), reply_version(messages[1])))
        return result

    return await committed(session, save())


async def confirmed_deadlines(
    session: AsyncSession, *, provider: ProviderKind, account_id: str, task_id: str
) -> tuple[ConfirmedDeadline, ...]:
    """Read a current, previously reviewed pair without opening Gmail."""
    if provider != ProviderKind.GMAIL:
        return ()
    pair = await _eligible(session, account_id, task_id)
    if pair is None or not await verified(session, pair):
        return ()
    result = _interpret(pair)
    return (result,) if result is not None else ()
