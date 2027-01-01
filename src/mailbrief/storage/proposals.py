"""Follow-up proposals for actions (ADR 0016), and the queries that derive them.

Rows change only through ORM objects, never bulk statements. actions.py imports this module,
so it must never import actions.py.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from pydantic import Field, HttpUrl
from sqlalchemy import ColumnElement, and_, exists, false, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mailbrief.domain.actions import ActionProposal, ActionStatus, DeadlineOrigin, ProposalState
from mailbrief.domain.analysis import (
    ANALYSIS_SCHEMA_VERSION,
    FollowUpKind,
    MessageAnalysis,
    TargetReason,
)
from mailbrief.domain.common import DomainModel, new_public_id
from mailbrief.domain.messages import own_addresses
from mailbrief.domain.preferences import sender_excluded
from mailbrief.storage.database import sorted_batches
from mailbrief.storage.follow_ups import unpack_events
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ActionSourceTable,
    ActionTable,
    AIConsentTable,
    AnalysisTable,
    DigestItemTable,
    MessageTable,
    OwnerPreferencesTable,
    ThreadCoverageTable,
    deadline_values,
)

# A pending proposal with its action's public ID, title, revision and deadline origin.
type PendingRow = tuple[ActionProposalTable, str, str, int, str | None]


def proposal_from_row(
    row: ActionProposalTable,
    public_id: str,
    title: str,
    revision: int,
    deadline_origin: str | None = None,
) -> ActionProposal:
    """Rebuild a stored proposal for the action with ``public_id``, ``title`` and, as loaded,
    ``revision`` and ``deadline_origin``: a new deadline replaces one the owner set."""
    return ActionProposal(
        id=row.id,
        action_public_id=public_id,
        action_title=title,
        action_revision=revision,
        kind=FollowUpKind(row.kind),
        state=ProposalState(row.state),
        **deadline_values(row),
        suggested_target_date=row.suggested_target_date,
        target_reason=None if row.target_reason is None else TargetReason(row.target_reason),
        evidence=row.evidence,
        object_text=row.object_text,
        provider_message_id=row.provider_message_id,
        subject=row.subject,
        sender_address=row.sender_address,
        received_at_utc=row.received_at_utc,
        web_link=HttpUrl(row.web_link),
        created_at_utc=row.created_at_utc,
        replaces_owner_deadline=(
            row.kind == FollowUpKind.NEW_DEADLINE.value
            and deadline_origin == DeadlineOrigin.OWNER.value
        ),
    )


@dataclass(frozen=True, slots=True)
class ThreadSource:
    """A live, open action and one of its sources in a thread being looked at."""

    action: ActionTable
    thread_id: str
    source: ActionSourceTable

    @property
    def provider_message_id(self) -> str:
        return self.source.provider_message_id

    @property
    def received_at_utc(self) -> datetime:
        return self.source.received_at_utc


class ThreadBasis(DomainModel):
    """Candidate identities, revisions, source set and committed provider observations."""

    revisions: dict[str, int]
    sources: str
    generation: int
    complete: bool


class ProposalBasis(DomainModel):
    """Snapshot from before asynchronous analysis. No task text or message bodies."""

    generation: str = Field(default_factory=new_public_id)
    account_id: int
    scope: str
    policy: str = ANALYSIS_SCHEMA_VERSION
    preferences_revision: int
    grants: dict[str, int]
    threads: dict[str, ThreadBasis]
    # Used only while publishing. The saved manifest checks its generation instead.
    selection_revisions: dict[int, int] = Field(default_factory=dict, exclude=True)


# Keep the account's current exclusions in the same read as its proposals.
# Filtering with the domain matcher preserves Unicode and subdomain semantics.
_EXCLUSIONS = select(OwnerPreferencesTable.excluded_senders_json).scalar_subquery()


_ACCOUNT_SCOPE = and_(
    AccountTable.provider == ActionProposalTable.provider,
    AccountTable.provider_account_id == ActionProposalTable.provider_account_id,
)


def _excluded(
    sender: str, rules: list[str] | None, primary: str, aliases: list[str] | None
) -> bool:
    if sender.strip().casefold() in own_addresses(primary, aliases):
        return True
    if rules is None:
        return False
    return (
        not isinstance(rules, list)
        or not all(isinstance(rule, str) for rule in rules)
        or sender_excluded(sender, rules)
    )


def _unchanged_support(
    proposal: ActionProposalTable, previous: AnalysisTable | None, new: MessageAnalysis
) -> bool:
    """Resolve the original event, including its object even when quoted separately."""
    if previous is None or previous.output_version != proposal.output_version:
        return False
    try:
        events, _, _, _ = unpack_events(previous.events_json, previous.evidence)
    except (ValueError, TypeError):
        return False
    matched = [
        event
        for event in events
        if event.kind.value == proposal.kind
        and event.evidence == proposal.evidence
        and (proposal.object_text is None or event.object_text == proposal.object_text)
    ]
    return len(matched) == 1 and matched[0] in new.events


def _current() -> tuple[ColumnElement[bool], ...]:
    """One gate shared by all pending views, Apply and Dismiss."""
    p = ActionProposalTable
    matching_output = exists().where(
        AnalysisTable.id == p.basis_analysis_id,
        AnalysisTable.message_id == p.message_id,
        AnalysisTable.output_version == p.output_version,
    )
    source_exists = exists().where(
        ActionSourceTable.action_id == p.action_id,
        ActionSourceTable.provider == p.provider,
        ActionSourceTable.provider_account_id == p.provider_account_id,
        ActionSourceTable.provider_thread_id == p.provider_thread_id,
        ActionSourceTable.received_at_utc < p.received_at_utc,
    )
    incomplete = (
        exists()
        .where(
            AccountTable.provider == p.provider,
            AccountTable.provider_account_id == p.provider_account_id,
            ThreadCoverageTable.account_id == AccountTable.id,
            ThreadCoverageTable.thread_id == p.provider_thread_id,
            or_(
                ThreadCoverageTable.complete.is_(False),
                ThreadCoverageTable.retracted_at_utc >= p.received_at_utc,
            ),
        )
        .correlate(p)
    )
    return (
        *_live_open(),
        p.basis_revision == ActionTable.revision,
        p.basis_policy == ANALYSIS_SCHEMA_VERSION,
        p.blocked_by.is_(None),
        p.match_pending.is_(False),
        p.superseded_by.is_(None),
        p.source_removed.is_(False),
        source_exists,
        ~incomplete,
        # An ordinary cache eviction leaves the deliberately retained snapshot usable.
        or_(p.message_id.is_(None), p.basis_analysis_id.is_(None), matching_output),
    )


def _live_open() -> tuple[ColumnElement[bool], ...]:
    """The conditions for a live, open action."""
    return (ActionTable.deleted_at_utc.is_(None), ActionTable.status == ActionStatus.OPEN.value)


class ProposalRepository:
    """Proposals and the actions and sources they are derived from."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, proposal_id: int) -> ActionProposalTable | None:
        return await self._session.get(ActionProposalTable, proposal_id, populate_existing=True)

    def add(self, row: ActionProposalTable) -> None:
        self._session.add(row)

    async def serialize(self) -> None:
        # The SQLite driver does not begin a physical transaction for a SELECT.
        # Reserve its single writer before reading mutable decision inputs. A false
        # predicate acquires that lock without changing any data, even on first use.
        await self._session.execute(
            update(ThreadCoverageTable)
            .where(false())
            .values(generation=ThreadCoverageTable.generation)
        )

    async def current(self, proposal_id: int) -> bool:
        return bool(await self.count_current([proposal_id]))

    async def capture(self, account: AccountTable, thread_ids: set[str]) -> ProposalBasis:
        sources = await self.thread_sources(
            account.provider, account.provider_account_id, thread_ids
        )
        revisions: dict[str, dict[str, int]] = {key: {} for key in thread_ids}
        source_keys: dict[str, list[tuple[str, str, str]]] = {key: [] for key in thread_ids}
        for source in sources:
            action = source.action
            revisions[source.thread_id][action.public_id] = action.revision
            source_keys[source.thread_id].append(
                (action.public_id, source.provider_message_id, source.received_at_utc.isoformat())
            )
        grants = await self._session.execute(
            select(AIConsentTable.id, AIConsentTable.grant_epoch).where(
                AIConsentTable.account_id == account.id, AIConsentTable.revoked_at_utc.is_(None)
            )
        )
        coverage = await self.coverage(account.id, thread_ids)
        revision = await self._session.scalar(select(OwnerPreferencesTable.revision))
        return ProposalBasis(
            account_id=account.id,
            preferences_revision=revision or 0,
            scope=sha256(
                repr((account.provider, account.provider_account_id)).encode()
            ).hexdigest(),
            grants={str(key): epoch for key, epoch in grants},
            threads={
                key: ThreadBasis(
                    revisions=revisions[key],
                    sources=sha256(repr(source_keys[key]).encode()).hexdigest(),
                    generation=coverage[key].generation if key in coverage else 0,
                    complete=coverage[key].complete if key in coverage else True,
                )
                for key in thread_ids
            },
        )

    async def coverage(
        self, account_id: int, thread_ids: set[str]
    ) -> dict[str, ThreadCoverageTable]:
        coverage: dict[str, ThreadCoverageTable] = {}
        for chunk in sorted_batches(thread_ids):
            states = await self._session.scalars(
                select(ThreadCoverageTable)
                .where(
                    ThreadCoverageTable.account_id == account_id,
                    ThreadCoverageTable.thread_id.in_(chunk),
                )
                .execution_options(populate_existing=True)
            )
            coverage.update({row.thread_id: row for row in states})
        return coverage

    async def count_current(self, ids: Iterable[int]) -> int:
        count = 0
        p = ActionProposalTable
        for chunk in sorted_batches(ids):
            rows = await self._session.execute(
                select(
                    p.sender_address,
                    _EXCLUSIONS,
                    AccountTable.email_address,
                    AccountTable.account_addresses,
                )
                .select_from(p)
                .join(ActionTable, p.action_id == ActionTable.id)
                .join(AccountTable, _ACCOUNT_SCOPE)
                .where(p.id.in_(chunk), *_current())
            )
            count += sum(
                not _excluded(sender, rules, primary, aliases)
                for sender, rules, primary, aliases in rows
            )
        return count

    async def history(
        self, account: AccountTable, thread_ids: set[str]
    ) -> list[ActionProposalTable]:
        rows: list[ActionProposalTable] = []
        for chunk in sorted_batches(thread_ids):
            rows.extend(
                await self._session.scalars(
                    select(ActionProposalTable)
                    .where(
                        ActionProposalTable.provider == account.provider,
                        ActionProposalTable.provider_account_id == account.provider_account_id,
                        ActionProposalTable.provider_thread_id.in_(chunk),
                    )
                    .execution_options(populate_existing=True)
                )
            )
        return rows

    async def replies(self, account_id: int, thread_ids: set[str]) -> list[MessageTable]:
        rows: list[MessageTable] = []
        for chunk in sorted_batches(thread_ids):
            rows.extend(
                await self._session.scalars(
                    select(MessageTable)
                    .where(
                        MessageTable.account_id == account_id,
                        MessageTable.conversation_id.in_(chunk),
                    )
                    .execution_options(populate_existing=True)
                )
            )
        return rows

    async def thread_sources(
        self, provider: str, provider_account_id: str, thread_ids: Iterable[str]
    ) -> list[ThreadSource]:
        """Every source in these threads of the account's live, open actions."""
        found: list[ThreadSource] = []
        for chunk in sorted_batches(thread_ids):
            result = await self._session.execute(
                select(ActionTable, ActionSourceTable)
                .join(ActionSourceTable, ActionSourceTable.action_id == ActionTable.id)
                .where(
                    *_live_open(),
                    ActionSourceTable.provider == provider,
                    ActionSourceTable.provider_account_id == provider_account_id,
                    ActionSourceTable.provider_thread_id.in_(chunk),
                )
                .order_by(ActionTable.id, ActionSourceTable.id)
                .execution_options(populate_existing=True)
            )
            for action, source in result.tuples():
                assert source.provider_thread_id is not None
                found.append(ThreadSource(action, source.provider_thread_id, source))
        return found

    async def sources_among(
        self, action_ids: Iterable[int], provider_message_ids: Iterable[str]
    ) -> set[tuple[int, str]]:
        """(action ID, provider message ID) for these actions' sources among these emails."""
        message_batches = list(sorted_batches(provider_message_ids))
        found: set[tuple[int, str]] = set()
        for chunk in sorted_batches(action_ids):
            for messages in message_batches:
                result = await self._session.execute(
                    select(
                        ActionSourceTable.action_id, ActionSourceTable.provider_message_id
                    ).where(
                        ActionSourceTable.action_id.in_(chunk),
                        ActionSourceTable.provider_message_id.in_(messages),
                    )
                )
                found.update(result.tuples())
        return found

    async def proposed_actions(
        self, provider: str, provider_account_id: str, provider_message_ids: Iterable[str]
    ) -> dict[str, set[int]]:
        """For each of these emails of the account, the IDs of the actions that have a
        proposal from it in any state, whether or not the action is still live and open."""
        found: dict[str, set[int]] = {}
        for chunk in sorted_batches(provider_message_ids):
            result = await self._session.execute(
                select(
                    ActionProposalTable.provider_message_id, ActionProposalTable.action_id
                ).where(
                    ActionProposalTable.provider == provider,
                    ActionProposalTable.provider_account_id == provider_account_id,
                    ActionProposalTable.provider_message_id.in_(chunk),
                )
            )
            for message_id, action_id in result.tuples():
                found.setdefault(message_id, set()).add(action_id)
        return found

    async def collisions(
        self, account: AccountTable, action_ids: Iterable[int], provider_message_ids: Iterable[str]
    ) -> set[tuple[int, str]]:
        """Refuse a legacy action/message key owned by a different scope.

        The original uniqueness constraint predates provider-account scoping.
        Never load, modify or expose the other account's proposal payload.
        """
        messages = list(sorted_batches(provider_message_ids))
        found: set[tuple[int, str]] = set()
        p = ActionProposalTable
        for chunk in sorted_batches(action_ids):
            for keys in messages:
                result = await self._session.execute(
                    select(p.action_id, p.provider_message_id).where(
                        p.action_id.in_(chunk),
                        p.provider_message_id.in_(keys),
                        or_(
                            p.provider != account.provider,
                            p.provider_account_id != account.provider_account_id,
                        ),
                    )
                )
                found.update(result.tuples())
        return found

    async def reconcile_outputs(
        self, outputs: Mapping[int, tuple[int, int, MessageAnalysis]]
    ) -> None:
        """Retire changed support under the analysis or saved digest's writer lock.

        Another input hash creates a separate analysis row. The existence of the
        old row alone cannot authorize a previously displayed decision.
        """
        p = ActionProposalTable
        for chunk in sorted_batches(outputs):
            found = await self._session.execute(
                select(p, MessageTable.id, AnalysisTable)
                .select_from(p)
                .join(
                    AccountTable,
                    and_(
                        AccountTable.provider == p.provider,
                        AccountTable.provider_account_id == p.provider_account_id,
                    ),
                )
                .join(
                    MessageTable,
                    and_(
                        MessageTable.account_id == AccountTable.id,
                        MessageTable.provider_message_id == p.provider_message_id,
                    ),
                )
                .outerjoin(
                    AnalysisTable,
                    and_(
                        AnalysisTable.id == p.basis_analysis_id,
                        AnalysisTable.message_id == p.message_id,
                    ),
                )
                .where(MessageTable.id.in_(chunk), p.superseded_by.is_(None))
                .execution_options(populate_existing=True)
            )
            for row, message_id, previous in found:
                # An unchanged quote may now conflict with a second event or task.
                # Hold it even if the run stops between analysis and digest save.
                if row.state == ProposalState.PENDING.value:
                    row.match_pending = True
                analysis_id, version, analysis = outputs[message_id]
                if row.message_id == message_id and row.basis_analysis_id == analysis_id:
                    if row.output_version == version:
                        continue
                elif _unchanged_support(row, previous, analysis):
                    continue
                # Preserve the decision and lifetime slot. Never redirect a stale
                # Apply callback at a different deadline using the same proposal ID.
                row.superseded_by = row.provider_message_id

    async def needs_review(self, digest_id: int) -> bool:
        """A changed pending decision needs review. Applied and dismissed ones stay quiet."""
        p = ActionProposalTable
        other = aliased(ActionProposalTable)
        replacement = (
            exists()
            .where(
                other.id != p.id,
                other.action_id == p.action_id,
                other.provider == p.provider,
                other.provider_account_id == p.provider_account_id,
                other.provider_message_id == p.provider_message_id,
                or_(other.superseded_by.is_(None), other.state != ProposalState.PENDING.value),
            )
            .correlate(p)
        )
        return bool(
            await self._session.scalar(
                select(
                    exists().where(
                        DigestItemTable.digest_id == digest_id,
                        DigestItemTable.message_id == p.message_id,
                        p.state == ProposalState.PENDING.value,
                        p.superseded_by == p.provider_message_id,
                        ~replacement,
                    )
                )
            )
        )

    async def pending_for_actions(
        self, action_ids: Sequence[int]
    ) -> dict[int, list[ActionProposalTable]]:
        """Pending proposals of these actions, oldest first, by action ID."""
        found: dict[int, list[ActionProposalTable]] = {}
        for chunk in sorted_batches(action_ids):
            result = await self._session.execute(
                select(
                    ActionProposalTable,
                    _EXCLUSIONS,
                    AccountTable.email_address,
                    AccountTable.account_addresses,
                )
                .join(ActionTable, ActionProposalTable.action_id == ActionTable.id)
                .join(AccountTable, _ACCOUNT_SCOPE)
                .where(
                    *_current(),
                    ActionProposalTable.action_id.in_(chunk),
                    ActionProposalTable.state == ProposalState.PENDING.value,
                )
                .order_by(ActionProposalTable.action_id, ActionProposalTable.id)
                .execution_options(populate_existing=True)
            )
            for row, rules, primary, aliases in result:
                if not _excluded(row.sender_address, rules, primary, aliases):
                    found.setdefault(row.action_id, []).append(row)
        return found

    async def pending(self, limit: int) -> list[PendingRow]:
        """Pending proposals of live, open actions, newest first, with each action's public
        ID, title, revision and deadline origin."""
        result = await self._session.stream(
            select(
                ActionProposalTable,
                ActionTable.public_id,
                ActionTable.title,
                ActionTable.revision,
                ActionTable.deadline_origin,
                _EXCLUSIONS,
                AccountTable.email_address,
                AccountTable.account_addresses,
            )
            .join(ActionTable, ActionProposalTable.action_id == ActionTable.id)
            .join(AccountTable, _ACCOUNT_SCOPE)
            .where(ActionProposalTable.state == ProposalState.PENDING.value, *_current())
            .order_by(ActionProposalTable.created_at_utc.desc(), ActionProposalTable.id.desc())
            .execution_options(populate_existing=True, yield_per=min(limit, 100))
        )
        found: list[PendingRow] = []
        try:
            async for row, public_id, title, revision, origin, rules, primary, aliases in result:
                if not _excluded(row.sender_address, rules, primary, aliases):
                    found.append((row, public_id, title, revision, origin))
                    if len(found) == limit:
                        break
        finally:
            await result.close()
        return found

    async def pending_for_messages(
        self, provider: str, account_email: str, provider_message_ids: Iterable[str]
    ) -> list[PendingRow]:
        """Pending proposals of live, open actions made from these emails of the account,
        with each action's public ID, title, revision and deadline origin, oldest first."""
        found: list[PendingRow] = []
        for chunk in sorted_batches(provider_message_ids):
            result = await self._session.execute(
                select(
                    ActionProposalTable,
                    ActionTable.public_id,
                    ActionTable.title,
                    ActionTable.revision,
                    ActionTable.deadline_origin,
                    _EXCLUSIONS,
                    AccountTable.email_address,
                    AccountTable.account_addresses,
                )
                .join(ActionTable, ActionProposalTable.action_id == ActionTable.id)
                .join(AccountTable, _ACCOUNT_SCOPE)
                .where(
                    AccountTable.provider == provider,
                    AccountTable.email_address == account_email,
                    ActionProposalTable.provider_message_id.in_(chunk),
                    ActionProposalTable.state == ProposalState.PENDING.value,
                    *_current(),
                )
                .order_by(ActionProposalTable.id)
                .execution_options(populate_existing=True)
            )
            found.extend(
                (row, public_id, title, revision, origin)
                for row, public_id, title, revision, origin, rules, primary, aliases in result
                if not _excluded(row.sender_address, rules, primary, aliases)
            )
        return found
