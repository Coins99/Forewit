"""Disposable verification receipts for direct replies. No extra mail text or headers."""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.messages import NormalizedMessage, ProviderKind, own_addresses
from mailbrief.domain.preferences import OwnerPreferences, sender_excluded
from mailbrief.storage.proposals import ProposalRepository
from mailbrief.storage.repositories import MessageRepository
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ActionSourceTable,
    ActionTable,
    MessageTable,
    ReplyEvidenceTable,
)


def same_source(row: ActionProposalTable | ActionSourceTable, mail: MessageTable) -> bool:
    """The scoped live row must still be the source that was attached."""
    return (
        mail.id == row.message_id
        and mail.provider_message_id == row.provider_message_id
        and mail.conversation_id == row.provider_thread_id
        and mail.received_at_utc == row.received_at_utc
        and mail.sender_address == row.sender_address
        and mail.subject == row.subject
    )


def support(message: NormalizedMessage) -> tuple[object, ...]:
    """Only identity, content and participant fields can establish this agreement."""
    return (
        message.provider.value,
        message.provider_account_id,
        message.conversation_id,
        message.provider_message_id,
        message.internet_message_id,
        message.received_at_utc.isoformat(),
        message.is_sent,
        message.sender.address,
        tuple(r.address for r in message.to_recipients),
        message.subject,
        message.body_preview,
    )


@dataclass(frozen=True, slots=True, repr=False)
class Pair:
    account_id: int
    action_id: int
    revision: int
    thread_id: str
    mine: frozenset[str]
    question_id: int
    reply_id: int
    question: NormalizedMessage
    reply: NormalizedMessage
    tasks: tuple[tuple[int, str], ...]
    source_ids: frozenset[str]
    generation: int
    preferences_revision: int
    # Cancel a review in progress on a concurrent refresh, even with identical previews.
    observed_at: tuple[datetime, datetime]

    def fingerprint(self, versions: tuple[str, str]) -> str:
        """Bind the scoped messages, task set, thread generation and preference revision."""
        values = (
            "direct-reply-v2",
            self.account_id,
            self.generation,
            self.preferences_revision,
            self.action_id,
            self.revision,
            self.thread_id,
            sorted(self.mine),
            self.question_id,
            self.reply_id,
            support(self.question),
            support(self.reply),
            sorted(self.source_ids),
            self.tasks,
            versions,
        )
        return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


async def latest_pair(
    session: AsyncSession, account_id: str, task_id: str, preferences: OwnerPreferences
) -> Pair | None:
    """Read only one tracked conversation. Full provider support is checked separately."""
    account = await session.scalar(
        select(AccountTable)
        .where(
            AccountTable.provider == ProviderKind.GMAIL,
            AccountTable.provider_account_id == account_id,
        )
        .execution_options(populate_existing=True)
    )
    if account is None:
        return None
    source = ActionSourceTable
    threads = await session.scalars(
        select(source.provider_thread_id)
        .join(ActionTable, source.action_id == ActionTable.id)
        .where(
            ActionTable.public_id == task_id,
            source.provider == account.provider,
            source.provider_account_id == account_id,
        )
        .distinct()
        .limit(2)
    )
    keys = list(threads)
    if len(keys) != 1 or not keys[0]:
        return None
    thread = keys[0]
    repo = ProposalRepository(session)
    state = (await repo.coverage(account.id, {thread})).get(thread)
    if state is None or not state.complete or not state.checked:
        return None
    items = list(
        await session.scalars(
            select(MessageTable)
            .where(MessageTable.account_id == account.id, MessageTable.conversation_id == thread)
            .order_by(MessageTable.received_at_utc.desc())
            .limit(3)
            .execution_options(populate_existing=True)
        )
    )
    if len(items) < 2:
        return None
    reply, question = items[:2]
    if (
        reply.received_at_utc <= question.received_at_utc
        or len(items) == 3
        and items[2].received_at_utc == question.received_at_utc
        or reply.review_declined_at_utc is not None
        or question.review_declined_at_utc is not None
        or state.retracted_at_utc is not None
        and state.retracted_at_utc >= question.received_at_utc
    ):
        return None
    sources = await repo.thread_sources(account.provider, account_id, [thread])
    target = [s for s in sources if s.action.public_id == task_id]
    if not target:
        return None
    # A durable source snapshot can outlive the account or move to another conversation.
    # It still belongs to the owner but cannot justify a fresh verification.
    originals = {
        m.provider_message_id: m
        for m in await MessageRepository(session).get_by_provider_ids(
            account.id, (s.provider_message_id for s in target)
        )
    }
    for link in target:
        original = originals.get(link.provider_message_id)
        if (
            original is None
            or not same_source(link.source, original)
            or link.received_at_utc >= question.received_at_utc
            or sender_excluded(original.sender_address, preferences.excluded_senders)
        ):
            return None
    action = target[0].action
    return Pair(
        account.id,
        action.id,
        action.revision,
        thread,
        own_addresses(account.email_address, account.account_addresses),
        question.id,
        reply.id,
        MessageRepository.to_domain(question, account_id, ProviderKind.GMAIL),
        MessageRepository.to_domain(reply, account_id, ProviderKind.GMAIL),
        tuple(sorted({(s.action.id, s.action.title) for s in sources})),
        frozenset(originals),
        state.generation,
        preferences.revision,
        (question.synced_at_utc, reply.synced_at_utc),
    )


async def save_review(session: AsyncSession, pair: Pair, versions: tuple[str, str]) -> None:
    fields = {
        "question_id": pair.question_id,
        "reply_id": pair.reply_id,
        "question_version": versions[0],
        "reply_version": versions[1],
        "basis": pair.fingerprint(versions),
    }
    stmt = insert(ReplyEvidenceTable).values(action_id=pair.action_id, **fields)
    await session.execute(stmt.on_conflict_do_update(index_elements=["action_id"], set_=fields))


async def clear_review(session: AsyncSession, task_id: str) -> None:
    task = select(ActionTable.id).where(ActionTable.public_id == task_id)
    await session.execute(delete(ReplyEvidenceTable).where(ReplyEvidenceTable.action_id.in_(task)))


async def verified(session: AsyncSession, pair: Pair) -> bool:
    receipt = await session.get(ReplyEvidenceTable, pair.action_id, populate_existing=True)
    return (
        receipt is not None
        and receipt.question_id == pair.question_id
        and receipt.reply_id == pair.reply_id
        and receipt.basis == pair.fingerprint((receipt.question_version, receipt.reply_version))
    )
