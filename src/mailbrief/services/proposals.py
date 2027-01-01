"""Follow-up proposals: derived from a brief's analyses, applied only by the owner (ADR 0016).

derive() stores proposals and never changes an action. apply() and undo_apply() are the only
changes a proposal makes, one action revision each, and never touch an action's title,
notes, steps or ownership. Errors carry static messages, and nothing logs mail or action
text.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from mailbrief.domain.actions import (
    Action,
    ActionActivityKind,
    ActionProposal,
    ActionStatus,
    DeadlineOrigin,
    ProposalState,
)
from mailbrief.domain.analysis import (
    ANALYSIS_SCHEMA_VERSION,
    MAX_FOLLOW_UPS,
    DeadlinePrecision,
    FollowUpEvent,
    FollowUpKind,
    FollowUpReview,
    MessageAnalysis,
)
from mailbrief.domain.common import new_public_id, utc_now
from mailbrief.domain.messages import NormalizedMessage, ProviderKind, is_own_message
from mailbrief.domain.preferences import sender_excluded
from mailbrief.services.actions import ActionConflictError, touch
from mailbrief.services.analysis import PlannedMessage
from mailbrief.services.deadlines import resolved, suggest_target_for
from mailbrief.services.preferences import OwnerZone, PreferencesService
from mailbrief.services.recurrence import Repeats
from mailbrief.services.threads import own_addresses
from mailbrief.services.writes import commit_once, committed
from mailbrief.storage.actions import ActionRepository
from mailbrief.storage.proposal_jobs import ProposalJobs, StaleBasisError
from mailbrief.storage.proposals import ProposalBasis, ProposalRepository, proposal_from_row
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ActionSourceTable,
    ActionTable,
    AnalysisTable,
    MessageTable,
    ThreadCoverageTable,
)
from mailbrief.text.clauses import (
    TaskCandidate,
    matching_task_ids,
    object_fingerprint,
    term_fingerprints,
)

logger = logging.getLogger(__name__)

MAX_PROPOSALS_PER_EMAIL: Final = 3
PROPOSAL_LIST_LIMIT: Final = 100
_NOT_FOUND: Final = "That proposal was not found."
_DECIDED: Final = "That proposal was already applied or dismissed."
_NOT_OPEN: Final = "The action is no longer open, so the proposal can't be applied."
_STALE: Final = "The action changed since it was loaded; reload it and try again."
_UNDO: Final = "Only an unchanged update can be undone."
_APPLIED: Final = "That proposal was applied; undo it instead."
# The action fields applying may change, restored by Undo.
_DATE_FIELDS: Final = ("deadline_date", "suggested_target_date", "target_date")
_TIME_FIELDS: Final = ("deadline_at_utc", "completed_at_utc")
_TEXT_FIELDS: Final = (
    "deadline_text",
    "deadline_precision",
    "deadline_timezone",
    "deadline_origin",
    "target_reason",
    "status",
)


class ProposalNotFoundError(LookupError):
    """No proposal has that ID."""

    def __init__(self) -> None:
        super().__init__(_NOT_FOUND)


type _Input = tuple[NormalizedMessage, MessageAnalysis, int | None, int | None, int | None]


def _block(row: ActionProposalTable, key: str) -> None:
    if key not in (row.blocked_by or ()):
        row.blocked_by = [*(row.blocked_by or ()), key]


def _release(row: ActionProposalTable, key: str) -> None:
    if row.blocked_by and key in row.blocked_by:
        row.blocked_by = [other for other in row.blocked_by if other != key] or None


def _is_deadline(
    analysis: FollowUpEvent,
    precision: str,
    text: str | None,
    day: date | None,
    at_utc: datetime | None,
    zone: str | None,
) -> bool:
    """Whether the email's deadline is this one: dated deadlines compare by day or instant
    and zone, an unresolved one by its words."""
    if precision != analysis.deadline_precision.value:
        return False
    if analysis.deadline_precision is DeadlinePrecision.UNRESOLVED:
        return text == analysis.deadline_text
    return (day, at_utc, zone) == (
        analysis.deadline_date,
        analysis.deadline_at_utc,
        analysis.deadline_timezone,
    )


def _same_effect(row: ActionProposalTable, event: FollowUpEvent) -> bool:
    return row.kind == event.kind.value and (
        event.kind is not FollowUpKind.NEW_DEADLINE
        or _is_deadline(
            event,
            row.deadline_precision,
            row.deadline_text,
            row.deadline_date,
            row.deadline_at_utc,
            row.deadline_timezone,
        )
    )


@dataclass(frozen=True, slots=True)
class _Match:
    event: FollowUpEvent
    repeat_keys: list[str] | None


def _coalesce(events: list[FollowUpEvent], previous: ActionProposalTable | None) -> _Match | None:
    """Keep one real quote, preferring existing support across reordered analyses."""

    def order(event: FollowUpEvent) -> tuple[bool, int, str, str]:
        retained = (
            previous is not None
            and previous.object_text == event.object_text
            and previous.evidence == event.evidence
        )
        return not retained, -len(event.object_text), event.object_text, event.evidence

    primary = min(events, key=order)
    keys = {object_fingerprint(e.object_text) for e in events}
    # A new analysis may omit an alternate reference. Forgetting it would let
    # a later replay transfer the owner's decision to a newly created task.
    if previous is not None and _same_effect(previous, primary):
        keys.update(previous.repeat_keys or ())
        if previous.object_text:
            keys.add(object_fingerprint(previous.object_text))
    if len(keys) > MAX_FOLLOW_UPS:
        return None
    keys.remove(object_fingerprint(primary.object_text))
    return _Match(primary, sorted(keys) or None)


def _decided(row: ActionProposalTable, event: FollowUpEvent) -> bool:
    """A decision covers all the references that supported the original change."""
    if row.state == ProposalState.PENDING.value or not _same_effect(row, event):
        return False
    if row.object_text is None:
        return row.evidence == event.evidence
    key = object_fingerprint(event.object_text)
    return key == object_fingerprint(row.object_text) or key in (row.repeat_keys or ())


def _match_events(
    analysis: MessageAnalysis,
    tasks: Sequence[TaskCandidate],
    same_message: Sequence[ActionProposalTable],
    collisions: set[tuple[int, str]],
    key: str,
) -> tuple[dict[int, _Match], bool, bool]:
    """Return unambiguous changes and distinguish no matching task from conflicting ones."""
    groups: dict[int, list[FollowUpEvent]] = {}
    contested: set[int] = set()
    if analysis.held_references:
        for task in tasks:
            terms = set(term_fingerprints(task.title))
            if any(terms.issuperset(ref) for ref in analysis.held_references):
                contested.add(task.action_id)
    unclear = analysis.review_reason is not None or (
        not analysis.events and analysis.follow_up is not FollowUpKind.NONE
    )
    for event in analysis.events:
        # Applying the update makes the message a source. It can no longer
        # match that task, but its event must not transfer to another task.
        if any(_decided(row, event) for row in same_message):
            continue
        targets = matching_task_ids(event, tasks)
        if len(targets) != 1:
            unclear = True
            contested.update(targets)
            continue
        target = targets.pop()
        if (target, key) in collisions:
            unclear = True
        elif target in groups and not groups[target][0].same_change(event):
            contested.add(target)
        else:
            groups.setdefault(target, []).append(event)
    previous = {(row.action_id, row.kind): row for row in same_message}
    matches = {}
    for target, events in groups.items():
        if target in contested:
            continue
        matched = _coalesce(events, previous.get((target, events[0].kind.value)))
        if matched is None:
            contested.add(target)
        else:
            matches[target] = matched
    return matches, not unclear and not contested, bool(contested)


def _same_deadline(action: ActionTable, analysis: FollowUpEvent) -> bool:
    """Whether the email's deadline is the action's already, or, while the owner's choice
    stands (they set or cleared the deadline), the email's deadline they replaced (B06):
    proposing it would change nothing, or undo their choice. Once an email's deadline is the
    action's again, the one the owner replaced earlier no longer counts.
    """
    current = _is_deadline(
        analysis,
        action.deadline_precision,
        action.deadline_text,
        action.deadline_date,
        action.deadline_at_utc,
        action.deadline_timezone,
    )
    if current or action.deadline_origin == DeadlineOrigin.EMAIL.value:
        return current
    return _is_deadline(
        analysis,
        action.stated_deadline_precision,
        action.stated_deadline_text,
        action.stated_deadline_date,
        action.stated_deadline_at_utc,
        action.stated_deadline_timezone,
    )


def _previous(action: ActionTable) -> dict[str, str | None]:
    """The fields applying may change, as JSON-safe text."""
    saved: dict[str, str | None] = {name: getattr(action, name) for name in _TEXT_FIELDS}
    for name in (*_DATE_FIELDS, *_TIME_FIELDS):
        value: date | datetime | None = getattr(action, name)
        saved[name] = None if value is None else value.isoformat()
    return saved


def _restore(action: ActionTable, saved: dict[str, str | None]) -> None:
    # An apply saved before B06 kept no origin; every deadline was an email's then.
    dated = saved["deadline_precision"] != DeadlinePrecision.NONE.value
    saved = {"deadline_origin": DeadlineOrigin.EMAIL.value if dated else None} | saved
    for name in _TEXT_FIELDS:
        setattr(action, name, saved[name])
    for name in _DATE_FIELDS:
        text = saved[name]
        setattr(action, name, None if text is None else date.fromisoformat(text))
    for name in _TIME_FIELDS:
        text = saved[name]
        setattr(action, name, None if text is None else datetime.fromisoformat(text))


def _new_row(
    action: ActionTable,
    account: AccountTable,
    message: NormalizedMessage,
    message_row_id: int | None,
    analysis: FollowUpEvent,
    timezone_name: str,
    now: datetime,
) -> ActionProposalTable:
    """A pending proposal with the email's snapshot, and the deadline for a new deadline."""
    row = ActionProposalTable(
        action_id=action.id,
        basis_revision=action.revision,
        basis_policy=ANALYSIS_SCHEMA_VERSION,
        message_id=message_row_id,
        kind=analysis.kind.value,
        state=ProposalState.PENDING.value,
        deadline_precision=DeadlinePrecision.NONE.value,
        evidence=analysis.evidence,
        object_text=analysis.object_text,
        provider=account.provider,
        provider_account_id=account.provider_account_id,
        provider_message_id=message.provider_message_id,
        provider_thread_id=message.conversation_id,
        subject=message.subject,
        sender_address=message.sender.address,
        web_link=str(message.web_link),
        received_at_utc=message.received_at_utc,
        source_added=False,
        created_at_utc=now,
    )
    if analysis.kind is FollowUpKind.NEW_DEADLINE:
        deadline = resolved(analysis)
        target, reason = suggest_target_for(deadline, message.received_at_utc, timezone_name)
        row.deadline_text = deadline.text
        row.deadline_precision = deadline.precision.value
        row.deadline_date = deadline.date
        row.deadline_at_utc = deadline.at_utc
        row.deadline_timezone = deadline.timezone
        row.suggested_target_date = target
        row.target_reason = None if reason is None else reason.value
    return row


class ProposalService:
    """Stores, lists and decides follow-up proposals.

    Every mutating method reads the clock once, commits once and rolls back on failure.
    A proposal that completes a repeating task makes its next occurrence, counted from
    today in ``zone`` (by default the owner's saved zone), as completing it would.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] = utc_now,
        zone: ZoneInfo | None = None,
    ) -> None:
        self._session = session
        self._clock = clock
        self._proposals = ProposalRepository(session)
        self._actions = ActionRepository(session)
        self._repeats = Repeats(
            session, self._actions, zone=OwnerZone(session, zone), id_factory=new_public_id
        )

    async def _write[T](self, operation: Callable[[datetime], Awaitable[T]]) -> T:
        try:
            return await commit_once(self._session, self._clock, operation)
        except StaleDataError as exc:
            raise ActionConflictError(_STALE) from exc

    async def _row(self, proposal_id: int) -> ActionProposalTable:
        row = await self._proposals.get(proposal_id)
        if row is None:
            raise ProposalNotFoundError()
        return row

    async def _action(self, row: ActionProposalTable) -> ActionTable:
        action = await self._session.get(ActionTable, row.action_id, populate_existing=True)
        assert action is not None  # A proposal goes with its action.
        return action

    async def _load(self, action: ActionTable) -> Action:
        return (await self._actions.load([action]))[0]

    async def capture(
        self, account: AccountTable, messages: Sequence[NormalizedMessage]
    ) -> ProposalBasis:
        """Capture task and source revisions before any asynchronous analysis."""
        revisions = await ProposalJobs(self._session).selection_revisions(
            account.id, {m.provider_message_id for m in messages}
        )
        basis = await self._proposals.capture(
            account, {m.conversation_id for m in messages if m.conversation_id}
        )
        return basis.model_copy(update={"selection_revisions": revisions})

    async def retry(
        self,
        account: AccountTable,
        local_date: date | None = None,
        *,
        generation: str | None = None,
    ) -> int:
        """Claim and finish each current job using saved support, without network access."""
        jobs = ProposalJobs(self._session)
        pending = await jobs.pending(account.id, local_date, generation)
        created = 0
        for key, saved in pending:

            async def run(now: datetime, digest_id: int = key, job: str = saved) -> int:
                digest = await jobs.claim(digest_id, job)
                if digest is None:
                    return 0
                inputs = await jobs.recover(account, digest)
                return await self._derive(account, inputs, digest.timezone_name, now)

            try:
                created += await self._write(run)
            except Exception as exc:
                await committed(
                    self._session, jobs.failed(key, saved, stale=isinstance(exc, StaleBasisError))
                )
                raise
        return created

    async def derive(
        self,
        account: AccountTable,
        planned: Sequence[PlannedMessage],
        timezone_name: str,
        *,
        basis: ProposalBasis | None = None,
    ) -> int:
        """Derive from in-memory local analyses with the same guards used on job recovery."""

        async def run(now: datetime) -> int:
            await self._proposals.serialize()
            if basis is not None:
                current = await self._proposals.capture(account, set(basis.threads))
                if (
                    current.model_copy(
                        update={
                            "generation": basis.generation,
                            "selection_revisions": basis.selection_revisions,
                        }
                    )
                    != basis
                ):
                    raise StaleBasisError
            inputs: list[_Input] = []
            for item in planned:
                if item.analysis is None:
                    continue
                message = item.ranked.message
                if (
                    basis is not None
                    and message.conversation_id
                    and message.conversation_id not in basis.threads
                ):
                    raise StaleBasisError
                version = None
                if item.analysis_row_id is not None:
                    row = await self._session.get(
                        AnalysisTable, item.analysis_row_id, populate_existing=True
                    )
                    if row is None or row.message_id != item.message_row_id:
                        raise StaleBasisError
                    version = row.output_version
                inputs.append(
                    (message, item.analysis, item.message_row_id, item.analysis_row_id, version)
                )
            return await self._derive(account, inputs, timezone_name, now)

        return await self._write(run)

    async def _derive(
        self, account: AccountTable, inputs: Sequence[_Input], timezone_name: str, now: datetime
    ) -> int:
        mine = own_addresses(account)
        exclusions = (await PreferencesService(self._session).get()).excluded_senders
        signals = [
            item
            for item in inputs
            if item[0].conversation_id
            and item[0].provider.value == account.provider
            and item[0].provider_account_id == account.provider_account_id
            and not is_own_message(item[0], mine)
            and not sender_excluded(item[0].sender.address, exclusions)
        ]
        threads = {item[0].conversation_id for item in signals if item[0].conversation_id}
        if not threads:
            return 0
        sources = await self._proposals.thread_sources(
            account.provider, account.provider_account_id, threads
        )
        latest: dict[str, dict[int, tuple[ActionTable, datetime]]] = {}
        support: dict[tuple[str, int], list[ActionSourceTable]] = {}
        for source in sources:
            support.setdefault((source.thread_id, source.action.id), []).append(source.source)
            by_action = latest.setdefault(source.thread_id, {})
            known = by_action.get(source.action.id)
            if known is None or source.received_at_utc > known[1]:
                by_action[source.action.id] = (source.action, source.received_at_utc)
        keys = {item[0].provider_message_id for item in signals}
        action_ids = {source.action.id for source in sources}
        already = await self._proposals.sources_among(action_ids, keys)
        collisions = await self._proposals.collisions(account, action_ids, keys)
        history = await self._proposals.history(account, threads)
        proposed = await self._proposals.proposed_actions(
            account.provider, account.provider_account_id, keys
        )
        cached = await self._proposals.replies(account.id, threads)
        replies = {m.provider_message_id: m for m in cached}
        coverage = await self._proposals.coverage(account.id, threads)
        fresh: list[ActionProposalTable] = []
        # Order by receipt. A tie never settles a conflict in favour of either ID.
        for message, analysis, message_id, analysis_id, version in sorted(
            signals, key=lambda item: (item[0].received_at_utc, item[0].provider_message_id)
        ):
            key, thread = message.provider_message_id, message.conversation_id
            assert thread is not None
            received = message.received_at_utc
            candidates = {
                action.id: action
                for action, since in latest.get(thread, {}).values()
                if since < received and (action.id, key) not in already
            }
            tasks = [TaskCandidate(a.id, a.title, a.ownership) for a in candidates.values()]
            related = [row for row in history if row.provider_thread_id == thread]
            same_message = [row for row in related if row.provider_message_id == key]
            matches, reviewed, ambiguous = _match_events(
                analysis, tasks, same_message, collisions, key
            )
            retracted = analysis.review_reason is FollowUpReview.RETRACTED
            state = coverage.get(thread)
            if retracted:
                if state is None:
                    state = ThreadCoverageTable(account_id=account.id, thread_id=thread)
                    self._session.add(state)
                    coverage[thread] = state
                if state.retracted_at_utc is None or state.retracted_at_utc < received:
                    state.retracted_at_utc = received
            withdrawn = (
                state is not None
                and state.retracted_at_utc is not None
                and received <= state.retracted_at_utc
            )
            if key in replies:
                reply = replies[key]
                if message_id is not None and (
                    message_id != reply.id
                    or thread != reply.conversation_id
                    or message.received_at_utc != reply.received_at_utc
                    or message.sender.address != reply.sender_address
                ):
                    raise StaleBasisError
                reply.follow_up_reviewed = reviewed
                reply.follow_up_ambiguous = ambiguous
            for prior in related:
                if prior.received_at_utc > received:
                    continue
                if prior.provider_message_id == key:
                    if prior.state == ProposalState.PENDING.value:
                        supported = matches.get(prior.action_id)
                        if supported is not None and _same_effect(prior, supported.event):
                            prior.match_pending = False
                        elif supported is not None or not reviewed or analysis_id is not None:
                            # In-memory partial signals have no authoritative output
                            # replacing an absent event. A conflict always holds it.
                            prior.match_pending = True
                    continue
                if prior.received_at_utc == received and prior.action_id in matches:
                    _block(prior, key)
                elif retracted or prior.action_id in matches:
                    prior.superseded_by = key
                elif reviewed:
                    _release(prior, key)
                else:
                    _block(prior, key)
            if withdrawn:
                continue
            used = proposed.setdefault(key, set())
            for target, match in matches.items():
                event = match.event
                action = candidates[target]
                previous = [row for row in related if row.action_id == target]
                same = [row for row in same_message if row.action_id == target]
                if any(row.state != ProposalState.PENDING.value for row in same):
                    continue
                existing = next((row for row in same if row.kind == event.kind.value), None)
                if existing is not None:
                    if (
                        existing.source_removed
                        or existing.superseded_by not in (None, key)
                        or existing.sender_address != message.sender.address
                        or existing.received_at_utc != received
                        or not _same_effect(existing, event)
                    ):
                        continue
                    if (
                        existing.superseded_by is None
                        and existing.basis_policy == ANALYSIS_SCHEMA_VERSION
                        and existing.basis_revision == action.revision
                        and existing.evidence == event.evidence
                        and existing.object_text == event.object_text
                    ):
                        existing.repeat_keys = match.repeat_keys
                        continue
                # A reply confirming the existing deadline leaves no proposal row.
                # Keep its receipt time scoped to this action and thread so a late
                # older (or simultaneous) instruction cannot override it on replay.
                snapshots = support[thread, target]
                if any(
                    source_row.deadline_confirmed_at_utc is not None
                    and source_row.deadline_confirmed_at_utc >= received
                    for source_row in snapshots
                ):
                    continue
                if event.kind is FollowUpKind.NEW_DEADLINE and _same_deadline(action, event):
                    for source_row in snapshots:
                        source_row.deadline_confirmed_at_utc = received
                    continue
                if target not in used and len(used) >= MAX_PROPOSALS_PER_EMAIL:
                    continue
                for old in same:
                    old.superseded_by = key
                row = _new_row(action, account, message, message_id, event, timezone_name, now)
                row.repeat_keys = match.repeat_keys
                row.basis_analysis_id = analysis_id
                row.output_version = version
                if existing is not None:
                    # Replace only a revalidated, equivalent pending change. A stale
                    # callback must never decide the new version by its old ID.
                    row.blocked_by = existing.blocked_by
                    history.remove(existing)
                    await self._session.delete(existing)
                    await self._session.flush()
                for old in previous:
                    if old.provider_message_id != key and old.received_at_utc == received:
                        _block(row, old.provider_message_id)
                    elif old.received_at_utc > received:
                        row.superseded_by = old.provider_message_id
                for later in cached:
                    if (
                        later.conversation_id == thread
                        and not later.follow_up_reviewed
                        and later.provider_message_id != key
                        and later.received_at_utc >= received
                        and not later.is_sent
                        and later.sender_address.strip().casefold() not in mine
                    ):
                        _block(row, later.provider_message_id)
                self._proposals.add(row)
                history.append(row)
                used.add(target)
                fresh.append(row)
        await self._session.flush()
        created = await self._proposals.count_current(row.id for row in fresh)
        logger.info("Follow-up proposals: %d created from %d messages", created, len(signals))
        return created

    async def get(self, proposal_id: int) -> ActionProposal:
        """A proposal in any state."""
        row = await self._row(proposal_id)
        action = await self._action(row)
        if row.state == ProposalState.PENDING.value:
            if action.deleted_at_utc is not None or action.status != ActionStatus.OPEN.value:
                raise ActionConflictError(_NOT_OPEN)
            if not await self._proposals.current(row.id):
                raise ActionConflictError(_STALE)
        return proposal_from_row(
            row, action.public_id, action.title, action.revision, action.deadline_origin
        )

    async def pending(self, limit: int = PROPOSAL_LIST_LIMIT) -> tuple[ActionProposal, ...]:
        """Pending proposals of live, open actions, newest first."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        rows = await self._proposals.pending(limit)
        return tuple(
            proposal_from_row(row, public_id, title, revision, origin)
            for row, public_id, title, revision, origin in rows
        )

    async def pending_for_messages(
        self, account_email: str, message_keys: Iterable[str]
    ) -> dict[str, tuple[ActionProposal, ...]]:
        """Pending proposals of live, open actions made from these Gmail messages of the
        account, by message ID; a message without any has no entry."""
        rows = await self._proposals.pending_for_messages(
            ProviderKind.GMAIL.value, account_email, message_keys
        )
        found: dict[str, list[ActionProposal]] = {}
        for row, public_id, title, revision, origin in rows:
            found.setdefault(row.provider_message_id, []).append(
                proposal_from_row(row, public_id, title, revision, origin)
            )
        return {key: tuple(proposals) for key, proposals in found.items()}

    async def apply(self, proposal_id: int, expected_revision: int) -> Action:
        """Apply a pending proposal to its live, open action, as one revision.

        A new deadline sets the deadline, as the email's even over one the owner set (B06),
        and the suggested target, and moves the target date only when it still equals the
        old suggested target; a cancellation or delivery
        completes the action. The email becomes a source, from local mail or else from the
        snapshot. What changed is kept for undo_apply(). Raises ActionConflictError unless
        the proposal is pending and the action is open and at ``expected_revision``.
        """

        async def run(now: datetime) -> Action:
            await self._proposals.serialize()
            row = await self._row(proposal_id)
            if row.state != ProposalState.PENDING.value:
                raise ActionConflictError(_DECIDED)
            action = await self._action(row)
            if action.deleted_at_utc is not None or action.status != ActionStatus.OPEN.value:
                raise ActionConflictError(_NOT_OPEN)
            if action.revision != expected_revision or not await self._proposals.current(row.id):
                raise ActionConflictError(_STALE)
            previous_status, previous_completed = action.status, action.completed_at_utc
            row.previous_json = _previous(action)
            if row.kind == FollowUpKind.NEW_DEADLINE.value:
                if action.target_date == action.suggested_target_date:
                    action.target_date = row.suggested_target_date  # The owner never moved it.
                action.deadline_text = row.deadline_text
                action.deadline_precision = row.deadline_precision
                action.deadline_date = row.deadline_date
                action.deadline_at_utc = row.deadline_at_utc
                action.deadline_timezone = row.deadline_timezone
                action.deadline_origin = DeadlineOrigin.EMAIL.value
                action.suggested_target_date = row.suggested_target_date
                action.target_reason = row.target_reason
            else:
                action.status = ActionStatus.COMPLETED.value
                action.completed_at_utc = now
                await self._repeats.follow(action, now)
            row.source_added = await self._add_source(action, row)
            row.state = ProposalState.APPLIED.value
            row.decided_at_utc = now
            touch(action, now)
            await self._actions.record_activity(
                action,
                (
                    ActionActivityKind.COMPLETED
                    if action.status == ActionStatus.COMPLETED.value
                    else ActionActivityKind.PROPOSAL_APPLIED
                ),
                now,
                previous_status=previous_status,
                previous_completed_at_utc=previous_completed,
            )
            row.applied_revision = action.revision
            return await self._load(action)

        return await self._write(run)

    async def _add_source(self, action: ActionTable, row: ActionProposalTable) -> bool:
        """Make the proposal's email a source; False when it already was one."""
        found = await self._session.execute(
            select(MessageTable, AccountTable)
            .join(AccountTable, MessageTable.account_id == AccountTable.id)
            .where(
                AccountTable.provider == row.provider,
                AccountTable.provider_account_id == row.provider_account_id,
                MessageTable.provider_message_id == row.provider_message_id,
            )
        )
        cached = found.tuples().first()
        if cached is not None:
            return await self._actions.add_source(action.id, cached[0], cached[1])
        return await self._actions.add_source_snapshot(
            ActionSourceTable(
                action_id=action.id,
                message_id=None,
                provider_message_id=row.provider_message_id,
                subject=row.subject,
                sender_address=row.sender_address,
                web_link=row.web_link,
                received_at_utc=row.received_at_utc,
                provider=row.provider,
                provider_account_id=row.provider_account_id,
                provider_thread_id=row.provider_thread_id,
            )
        )

    async def undo_apply(self, proposal_id: int, expected_revision: int) -> Action:
        """Reverse apply() while the action is exactly as it left it, as one revision.

        The action's previous deadline, targets and status come back, the source the apply
        added goes unless it is the action's last, and the proposal is pending again.
        Raises ActionConflictError otherwise.
        """

        async def run(now: datetime) -> Action:
            await self._proposals.serialize()
            row = await self._row(proposal_id)
            action = await self._action(row)
            saved = row.previous_json
            if (
                row.state != ProposalState.APPLIED.value
                or saved is None
                or action.deleted_at_utc is not None
                or action.revision != expected_revision
                or row.applied_revision != expected_revision
            ):
                raise ActionConflictError(_UNDO)
            if action.status != ActionStatus.OPEN.value:
                await self._repeats.withdraw(action, now)
            _restore(action, saved)
            if row.source_added and await self._actions.source_count(action.id) > 1:
                await self._actions.remove_source(action.id, row.provider_message_id)
            row.state = ProposalState.PENDING.value
            row.previous_json = None
            row.source_added = False
            row.applied_revision = None
            row.decided_at_utc = None
            touch(action, now)
            if row.basis_revision is not None:
                row.basis_revision = action.revision
            await self._actions.record_activity(
                action, ActionActivityKind.UNDO, now, undo_of_revision=expected_revision
            )
            return await self._load(action)

        return await self._write(run)

    async def dismiss(self, proposal_id: int) -> None:
        """Dismiss a pending proposal; it is never proposed again. No action revision."""

        async def run(now: datetime) -> None:
            await self._proposals.serialize()
            row = await self._row(proposal_id)
            if row.state == ProposalState.APPLIED.value:
                raise ActionConflictError(_APPLIED)
            if row.state == ProposalState.PENDING.value:
                if not await self._proposals.current(row.id):
                    raise ActionConflictError(_STALE)
                row.state = ProposalState.DISMISSED.value
                row.decided_at_utc = now

        await self._write(run)

    async def restore(self, proposal_id: int) -> None:
        """Make a dismissed proposal pending again. No action revision."""

        async def run(now: datetime) -> None:
            await self._proposals.serialize()
            row = await self._row(proposal_id)
            if row.state == ProposalState.APPLIED.value:
                raise ActionConflictError(_APPLIED)
            if row.state == ProposalState.DISMISSED.value:
                if not await self._proposals.current(row.id):
                    raise ActionConflictError(_STALE)
                row.state = ProposalState.PENDING.value
                row.decided_at_utc = None

        await self._write(run)
