"""Transactional proposal invalidation on scoped, committed provider observations."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from hashlib import sha256

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.messages import NormalizedMessage, own_addresses
from mailbrief.storage.database import sorted_batches
from mailbrief.storage.proposals import ProposalRepository
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ActionSourceTable,
    MessageTable,
    ReplyEvidenceTable,
    ThreadCoverageTable,
)


def reply_version(message: NormalizedMessage) -> str:
    """A missing or changed provider revision invalidates a previous verification."""
    if not message.provider_revision or not message.labels_known or not message.label_fingerprint:
        return ""
    return sha256(message.provider_revision.encode()).hexdigest()


async def invalidate_reviews(
    session: AsyncSession, saved: Sequence[MessageTable], fresh: Mapping[str, NormalizedMessage]
) -> None:
    """A body can change outside its preview. Never reuse a superseded verification."""
    model = ReplyEvidenceTable
    observed = {row.id: fresh[row.provider_message_id] for row in saved}
    for chunk in sorted_batches(observed):
        rows = await session.scalars(
            select(model)
            .where(or_(model.question_id.in_(chunk), model.reply_id.in_(chunk)))
            .execution_options(populate_existing=True)
        )
        for row in rows:
            for key, expected in (
                (row.question_id, row.question_version),
                (row.reply_id, row.reply_version),
            ):
                if key in observed and reply_version(observed[key]) != expected:
                    await session.delete(row)
                    break


def content_key(message: MessageTable) -> tuple[object, ...]:
    """Skip duplicate delivery and mailbox label/read changes."""
    return (
        message.conversation_id,
        message.received_at_utc,
        message.sender_address,
        message.subject,
        message.body_preview,
        message.is_sent,
        message.internet_message_id,
    )


async def set_coverage(
    session: AsyncSession, account_id: int, thread_ids: Iterable[str], *, complete: bool | None
) -> None:
    """Advance on a new observation, or when coverage changes. Never infer a removal."""
    table = ThreadCoverageTable
    for chunk in sorted_batches(thread_ids):
        statement = insert(table).values(
            [
                {
                    "account_id": account_id,
                    "thread_id": key,
                    "generation": 1,
                    "complete": complete is not False,
                    "checked": complete is True,
                }
                for key in chunk
            ]
        )
        values = {"generation": table.generation + 1}
        if complete is not None:
            values["complete"] = statement.excluded.complete
            values["checked"] = statement.excluded.checked
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["account_id", "thread_id"],
                set_=values,
                where=None
                if complete is None
                else or_(table.complete != complete, table.checked != complete),
            )
        )


async def observe(
    session: AsyncSession,
    account_id: int,
    rows: Sequence[MessageTable],
    previous: dict[str, tuple[object, ...]],
) -> None:
    changed = [m for m in rows if previous.get(m.provider_message_id) != content_key(m)]
    affected = {m.conversation_id for m in changed if m.conversation_id}
    for message in changed:
        old = previous.get(message.provider_message_id)
        if old is not None:
            message.follow_up_reviewed = False
            message.follow_up_ambiguous = False
            if isinstance(old[0], str):
                affected.add(old[0])
    if not affected:
        return
    account = await session.get(AccountTable, account_id)
    assert account is not None
    mine = own_addresses(account.email_address, account.account_addresses)
    repo = ProposalRepository(session)
    sources = await repo.thread_sources(account.provider, account.provider_account_id, affected)
    history = await repo.history(account, affected)
    tracked = {source.thread_id for source in sources}
    tracked.update(row.provider_thread_id for row in history if row.provider_thread_id)
    await set_coverage(session, account_id, tracked, complete=None)
    changed_keys = {
        message.provider_message_id
        for message in changed
        if message.provider_message_id in previous
    }
    changed_sources = {
        source.action.id for source in sources if source.provider_message_id in changed_keys
    }
    for row in history:
        if row.action_id in changed_sources:
            row.source_removed = True
        for message in changed:
            key = message.provider_message_id
            if key == row.provider_message_id:
                if key in previous or (
                    message.is_sent
                    or message.conversation_id != row.provider_thread_id
                    or message.sender_address != row.sender_address
                    or message.received_at_utc != row.received_at_utc
                    or message.subject != row.subject
                ):
                    row.superseded_by = key
            elif (
                message.conversation_id == row.provider_thread_id
                and message.received_at_utc >= row.received_at_utc
                and not message.is_sent
                and message.sender_address.strip().casefold() not in mine
                and key not in (row.blocked_by or ())
            ):
                row.blocked_by = [*(row.blocked_by or ()), key]


async def reconcile_support(
    session: AsyncSession,
    account: AccountTable,
    thread_id: str,
    since_utc: datetime,
    observed: set[str],
    discarded: frozenset[str],
) -> None:
    """Hold missing support until seen again. Only explicit removals release other blockers."""
    # A complete read that omits either side of an agreement retires the receipt.
    # The cache can keep both messages for offline browsing.
    missing = select(MessageTable.id).where(
        MessageTable.account_id == account.id,
        MessageTable.conversation_id == thread_id,
        MessageTable.received_at_utc > since_utc,
        MessageTable.provider_message_id.not_in(observed),
    )
    await session.execute(
        delete(ReplyEvidenceTable).where(
            or_(
                ReplyEvidenceTable.question_id.in_(missing),
                ReplyEvidenceTable.reply_id.in_(missing),
            )
        )
    )
    history = await ProposalRepository(session).history(account, {thread_id})
    changed = False
    for row in history:
        blockers = [key for key in row.blocked_by or () if key not in discarded]
        support = row.provider_message_id
        if row.received_at_utc > since_utc:
            if support in observed and support in blockers:
                blockers.remove(support)
            elif support not in observed and support not in discarded and support not in blockers:
                blockers.append(support)
        if blockers != (row.blocked_by or []):
            row.blocked_by = blockers or None
            changed = True
    if changed:
        await set_coverage(session, account.id, [thread_id], complete=None)


async def discard(
    session: AsyncSession, account_id: int, provider_message_ids: Iterable[str]
) -> None:
    """Flag only explicit provider removals. Snapshot retention alone is not a removal."""
    keys = set(provider_message_ids)
    if not keys:
        return
    repo = ProposalRepository(session)
    await repo.serialize()
    account = await session.get(AccountTable, account_id)
    assert account is not None
    affected: set[str] = set()
    baseline_threads: set[str] = set()
    changed: set[str] = set()
    source_actions: set[int] = set()
    for chunk in sorted_batches(keys):
        cached = await session.scalars(
            select(MessageTable.conversation_id).where(
                MessageTable.account_id == account.id, MessageTable.provider_message_id.in_(chunk)
            )
        )
        changed.update(key for key in cached if key)
        affected.update(changed)
        for model in (ActionSourceTable, ActionProposalTable):
            result = await session.execute(
                select(model.action_id, model.provider_thread_id).where(
                    model.provider == account.provider,
                    model.provider_account_id == account.provider_account_id,
                    model.provider_message_id.in_(chunk),
                )
            )
            for action_id, thread_id in result:
                if model is ActionSourceTable:
                    source_actions.add(action_id)
                    if thread_id:
                        baseline_threads.add(thread_id)
                if thread_id:
                    affected.add(thread_id)
    history = await repo.history(account, affected)
    for row in history:
        # Outside a complete thread read (e.g. a body or Inbox observation),
        # retire this blocker but require fresh coverage before showing the row.
        if row.blocked_by and keys.intersection(row.blocked_by):
            row.blocked_by = [key for key in row.blocked_by if key not in keys] or None
            if row.provider_thread_id:
                baseline_threads.add(row.provider_thread_id)
        if row.provider_message_id in keys or row.action_id in source_actions:
            if not row.source_removed and row.provider_thread_id:
                changed.add(row.provider_thread_id)
            row.source_removed = True
    await set_coverage(session, account_id, changed - baseline_threads, complete=None)
    # A confirmed removal of the action's own support also prevents a new proposal
    # until a complete tracked-thread read, even when no proposal existed yet.
    await set_coverage(session, account_id, baseline_threads, complete=False)
