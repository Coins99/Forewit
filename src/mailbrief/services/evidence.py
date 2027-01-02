"""Read scoped task evidence. One bounded set of queries per batch, no body reads."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from mailbrief.domain.actions import Action, ActionStatus, ProposalState
from mailbrief.domain.analysis import DeadlinePrecision, FollowUpKind
from mailbrief.domain.evidence import Change, Citation, DeadlineValue, TaskEvidence
from mailbrief.domain.messages import AccountIdentity, ProviderKind, own_addresses
from mailbrief.domain.preferences import OwnerPreferences, sender_excluded
from mailbrief.services.actions import ActionNotFoundError
from mailbrief.services.assent import confirmed_deadlines
from mailbrief.services.preferences import PreferencesService, PreferencesUnavailableError
from mailbrief.services.search import search_account
from mailbrief.storage.database import sorted_batches
from mailbrief.storage.proposals import ProposalRepository
from mailbrief.storage.reply_evidence import same_source
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ActionSourceTable,
    ActionTable,
    DeadlineColumns,
    MessageTable,
)

_TASKS = (
    select(ActionTable)
    .where(ActionTable.deleted_at_utc.is_(None))
    .options(
        load_only(
            ActionTable.id,
            ActionTable.public_id,
            ActionTable.title,
            ActionTable.status,
            ActionTable.revision,
            ActionTable.deadline_date,
            ActionTable.deadline_at_utc,
            ActionTable.deadline_precision,
        )
    )
    .execution_options(populate_existing=True)
)


def _deadline(row: DeadlineColumns) -> DeadlineValue:
    return DeadlineValue(
        row.deadline_date,
        row.deadline_at_utc,
        row.deadline_precision == DeadlinePrecision.UNRESOLVED,
    )


def local_evidence(action: Action | ActionTable) -> TaskEvidence:
    return TaskEvidence(
        action.public_id,
        action.title,
        action.revision,
        ActionStatus(action.status),
        _deadline(action) if isinstance(action, ActionTable) else DeadlineValue.of(action),
        "local",
        "Showing the saved task only. No mail sources were checked.",
    )


def _quote(row: ActionProposalTable) -> tuple[str, ...]:
    if row.object_text and row.object_text not in row.evidence:
        return (row.object_text, row.evidence)
    return (row.evidence,)


def _citation(mail: MessageTable, excerpts: tuple[str, ...] = ()) -> Citation:
    return Citation(
        mail.provider_message_id,
        mail.conversation_id or "",
        mail.received_at_utc,
        excerpts,
        mail.web_link,
    )


async def _with_coverage(
    session: AsyncSession,
    account: AccountTable,
    rules: tuple[str, ...],
    records: dict[int, TaskEvidence],
    incomplete: set[int],
) -> None:
    """Check each distinct thread once. A timestamp tie cannot settle another message."""
    threads = {link.thread_id for row in records.values() for link in row.linked}
    states = await ProposalRepository(session).coverage(account.id, threads)
    mine = own_addresses(account.email_address, account.account_addresses)
    pending: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    m = MessageTable
    for batch in sorted_batches(threads):
        unread = await session.execute(
            select(
                m.conversation_id, m.received_at_utc, m.provider_message_id, m.sender_address
            ).where(
                m.account_id == account.id,
                m.conversation_id.in_(batch),
                m.is_sent.is_(False),
                or_(m.follow_up_reviewed.is_(False), m.follow_up_ambiguous.is_(True)),
            )
        )
        for thread, received, key, sender in unread:
            if (
                thread
                and sender.strip().casefold() not in mine
                and not sender_excluded(sender, rules)
            ):
                pending[thread].append((received, key))
    for key, record in records.items():
        if not record.linked:
            continue
        sources = (*record.linked, *(s for c in record.changes for s in c.sources))
        cited = {s.message_id for s in sources}
        latest: dict[str, datetime] = {}
        for source in sources:
            when = source.received_at_utc
            latest[source.thread_id] = max(when, latest.get(source.thread_id, when))
        for thread, since in latest.items():
            state = states.get(thread)
            if (
                state is None
                or not state.checked
                or not state.complete
                or (state.retracted_at_utc is not None and state.retracted_at_utc >= since)
                or any(when >= since and msg not in cited for when, msg in pending[thread])
            ):
                incomplete.add(key)
                break
        conflict = len({(c.kind, c.value) for c in record.changes}) > 1
        if conflict:
            reason = "Replies disagree. Check the sources before changing this task."
        elif key in incomplete:
            reason = "Some mail could not be verified. The saved task remains authoritative."
        else:
            reason = "Based on the last saved thread check. Newer mail may exist."
        records[key] = replace(
            record,
            conflict=conflict,
            reason=reason,
            coverage="partial" if key in incomplete else "checked",
        )


async def _enrich(
    session: AsyncSession,
    records: dict[int, TaskEvidence],
    account: AccountTable,
    rules: tuple[str, ...],
    *,
    reply_evidence: bool = False,
    deadlines_only: bool = False,
) -> None:
    pending = await ProposalRepository(session).pending_for_actions(list(records))
    ids = list(pending) if deadlines_only else list(records)
    incomplete: set[int] = set()
    for batch in sorted_batches(ids):
        links: dict[int, dict[str, Citation]] = defaultdict(dict)
        changes: dict[int, list[Change]] = defaultdict(list)
        src = ActionSourceTable
        sources = await session.execute(
            select(src, MessageTable)
            .outerjoin(MessageTable, MessageTable.id == src.message_id)
            .where(src.action_id.in_(batch))
            .order_by(src.received_at_utc, src.id)
            .execution_options(populate_existing=True)
        )
        for link, mail in sources:
            if (
                link.provider != account.provider
                or link.provider_account_id != account.provider_account_id
                or not link.provider_thread_id
                or mail is None
                or mail.account_id != account.id
                or not same_source(link, mail)
                or sender_excluded(mail.sender_address, rules)
            ):
                incomplete.add(link.action_id)
                continue
            links[link.action_id][link.provider_message_id] = _citation(mail)

        p = ActionProposalTable
        rows = await session.execute(
            select(p, MessageTable)
            .outerjoin(MessageTable, MessageTable.id == p.message_id)
            .where(
                p.action_id.in_(batch),
                p.provider == account.provider,
                p.provider_account_id == account.provider_account_id,
                p.state != ProposalState.DISMISSED.value,
            )
            .order_by(p.received_at_utc.desc(), p.id.desc())
            .execution_options(populate_existing=True)
        )
        for row, mail in rows:
            key = row.action_id
            applied = row.state == ProposalState.APPLIED.value
            if applied and row.applied_revision != records[key].revision:
                continue
            if row.superseded_by and row.superseded_by != row.provider_message_id:
                continue
            if not any(c.thread_id == row.provider_thread_id for c in links[key].values()):
                continue
            if (
                row.superseded_by
                or row.source_removed
                or mail is None
                or mail.account_id != account.id
                or not same_source(row, mail)
                or sender_excluded(mail.sender_address, rules)
            ):
                incomplete.add(key)
                continue
            citation = _citation(mail, _quote(row))
            if applied:
                if citation.message_id in links[key]:
                    links[key][citation.message_id] = citation
            elif (
                row in pending.get(key, ())
                and row.basis_revision == records[key].revision
                and any(
                    c.thread_id == citation.thread_id
                    and c.received_at_utc < citation.received_at_utc
                    for c in links[key].values()
                )
            ):
                changes[key].append(Change(FollowUpKind(row.kind), _deadline(row), (citation,)))
            else:
                incomplete.add(key)
        for key, linked in links.items():
            if not linked:
                continue
            record = records[key]
            if reply_evidence:
                verified = await confirmed_deadlines(
                    session,
                    provider=ProviderKind.GMAIL,
                    account_id=account.provider_account_id,
                    task_id=record.task_id,
                )
                for item in verified:
                    if item.revision == record.revision and any(
                        c.thread_id == item.question.thread_id for c in linked.values()
                    ):
                        changes[key].append(
                            Change(
                                FollowUpKind.NEW_DEADLINE,
                                DeadlineValue(day=item.deadline_date),
                                (item.question, item.reply),
                                agreement=True,
                            )
                        )
            records[key] = replace(
                record, linked=tuple(linked.values()), changes=tuple(changes[key])
            )
    await _with_coverage(session, account, rules, records, incomplete)


async def open_deadlines(
    session: AsyncSession, account: AccountTable | None, preferences: OwnerPreferences | None
) -> tuple[TaskEvidence, ...]:
    """Saved deadlines remain available even if the exclusions JSON cannot be decoded."""
    tasks = await session.scalars(
        _TASKS.where(ActionTable.status == ActionStatus.OPEN.value).order_by(ActionTable.id)
    )
    records = {task.id: local_evidence(task) for task in tasks}
    if account is not None and preferences is not None:
        await _enrich(session, records, account, preferences.excluded_senders, deadlines_only=True)
    return tuple(records.values())


async def task_evidence_batch(
    session: AsyncSession,
    task_ids: Sequence[str],
    identity: AccountIdentity | None,
    *,
    reply_evidence: bool = False,
) -> tuple[TaskEvidence, ...]:
    records: dict[int, TaskEvidence] = {}
    for batch in sorted_batches(task_ids):
        tasks = await session.scalars(_TASKS.where(ActionTable.public_id.in_(batch)))
        records.update((task.id, local_evidence(task)) for task in tasks)
    if records and identity and identity.provider is ProviderKind.GMAIL:
        try:
            rules = (await PreferencesService(session).get()).excluded_senders
        except PreferencesUnavailableError:
            pass
        else:
            account = await search_account(
                session, identity.email_address, identity.provider_account_id
            )
            if account is not None:
                await _enrich(session, records, account, rules, reply_evidence=reply_evidence)
    by_id = {r.task_id: r for r in records.values()}
    return tuple(by_id[k] for k in task_ids if k in by_id)


async def task_evidence(
    session: AsyncSession,
    task_id: str,
    identity: AccountIdentity | None,
    *,
    reply_evidence: bool = False,
) -> TaskEvidence:
    records = await task_evidence_batch(session, [task_id], identity, reply_evidence=reply_evidence)
    if not records:
        raise ActionNotFoundError("That action was not found.")
    return records[0]
