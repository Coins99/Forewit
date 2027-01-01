"""Follow-up proposals: derived from analyses, applied, undone, dismissed and restored."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.actions import (
    Action,
    ActionEdit,
    ActionFilter,
    ActionPriority,
    ActionStatus,
    DeadlineOrigin,
    ProposalState,
    StepEdit,
)
from mailbrief.domain.analysis import (
    ActionOwnership,
    DeadlinePrecision,
    FollowUpEvent,
    FollowUpKind,
    FollowUpReview,
    MessageAnalysis,
    TargetReason,
)
from mailbrief.domain.briefs import AnalysisOutcome
from mailbrief.domain.digests import DigestCoverage
from mailbrief.domain.messages import (
    AccountIdentity,
    EmailContact,
    NormalizedMessage,
    ProviderKind,
    RankedMessage,
)
from mailbrief.domain.preferences import PreferencesEdit
from mailbrief.domain.recurrence import RepeatEdit, RepeatFrequency, RepeatRule
from mailbrief.infra.tasks import OperationStopped
from mailbrief.services.actions import ActionConflictError, ActionService
from mailbrief.services.analysis import PlannedMessage
from mailbrief.services.calendar import DayWindow
from mailbrief.services.digest import DigestService
from mailbrief.services.preferences import PreferencesService
from mailbrief.services.proposals import (
    MAX_PROPOSALS_PER_EMAIL,
    ProposalNotFoundError,
    ProposalService,
)
from mailbrief.storage.actions import ActionRepository
from mailbrief.storage.database import Database
from mailbrief.storage.proposal_jobs import StaleBasisError
from mailbrief.storage.proposals import ProposalBasis
from mailbrief.storage.repositories import (
    AccountRepository,
    AnalysisRepository,
    ConsentRepository,
    DigestRepository,
    MessageRepository,
)
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ActionSourceTable,
    ActionTable,
    MessageTable,
)
from mailbrief.storage.thread_state import reconcile_support, set_coverage
from tests.factories import Clock, make_analysis, make_message

ZONE = "America/Toronto"
SOURCE_AT = datetime(2026, 9, 28, 12, tzinfo=UTC)  # A Monday.
REPLY_AT = datetime(2026, 9, 30, 13, tzinfo=UTC)
NOW = datetime(2026, 9, 30, 15, tzinfo=UTC)
MOVE = "Can we move this to next Monday?"
FRIDAY: dict[str, Any] = {
    "deadline_text": "Friday",
    "deadline_precision": "date",
    "deadline_date": date(2026, 10, 2),
    "deadline_timezone": ZONE,
    "suggested_target_date": date(2026, 10, 1),
    "target_reason": "working_day_before",
    "target_date": date(2026, 10, 1),
}


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def service(session: AsyncSession, clock: Clock) -> ProposalService:
    return ProposalService(session, clock=clock)


async def account(session: AsyncSession, provider_account_id: str = "gmail-1") -> AccountTable:
    row = await AccountRepository(session).upsert(
        AccountIdentity(
            provider=ProviderKind.GMAIL,
            provider_account_id=provider_account_id,
            email_address=f"{provider_account_id}@example.com",
        )
    )
    await session.commit()
    return row


def email(
    key: str, thread: str | None = "deck", at: datetime = REPLY_AT, owner: str = "gmail-1"
) -> NormalizedMessage:
    return make_message(
        provider=ProviderKind.GMAIL,
        provider_account_id=owner,
        provider_message_id=key,
        conversation_id=thread,
        subject=f"Re: {key}",
        sender=EmailContact(name="Sam", address="sam@example.com"),
        received_at_utc=at,
        web_link=f"https://mail.google.com/mail/u/#all/{key}",
    )


async def cache(session: AsyncSession, owner: AccountTable, message: NormalizedMessage) -> int:
    (row,) = await MessageRepository(session).upsert_messages(owner.id, [message])
    await session.commit()
    return row.id


async def action(
    session: AsyncSession,
    owner: AccountTable,
    sources: list[NormalizedMessage],
    *,
    status: str = "open",
    deleted: bool = False,
    minutes: int = 0,
    **fields: Any,
) -> str:
    """An action whose sources are these cached messages of ``owner``."""
    values: dict[str, Any] = {"deadline_precision": "none", **fields}
    if values["deadline_precision"] != "none":
        values.setdefault("deadline_origin", "email")
    row = await ActionRepository(session).add_action(
        ActionTable(
            public_id=str(uuid.uuid4()),
            title=values.pop("title", "Send the deck"),
            ownership="waiting_for",
            waiting_since_utc=SOURCE_AT + timedelta(minutes=minutes),
            status=status,
            notes="Ask Sam first.",
            created_at_utc=SOURCE_AT + timedelta(minutes=minutes),
            updated_at_utc=SOURCE_AT,
            completed_at_utc=SOURCE_AT if status == "completed" else None,
            deleted_at_utc=SOURCE_AT if deleted else None,
            revision=1,
            **values,
        )
    )
    repository = ActionRepository(session)
    repository.add_step(row.id, 0, "Collect the figures", None)
    for source in sources:
        message = await MessageRepository(session).get_by_provider_message_id(
            owner.id, source.provider_message_id
        )
        assert message is not None
        account_row = await session.get(AccountTable, message.account_id)
        assert account_row is not None
        await repository.add_source(row.id, message, account_row)
    await session.commit()
    return row.public_id


def signal(
    kind: FollowUpKind, *, objects: tuple[str, ...] = ("deck",), **deadline: Any
) -> MessageAnalysis:
    """An analysis with a follow-up signal; a new deadline defaults to next Monday."""
    values: dict[str, Any] = {
        "deadline_text": None,
        "deadline_precision": DeadlinePrecision.NONE,
        "deadline_date": None,
        "deadline_at_utc": None,
        "deadline_timezone": None,
    }
    if kind is FollowUpKind.NEW_DEADLINE:
        values.update(
            deadline_text="next Monday",
            deadline_precision=DeadlinePrecision.DATE,
            deadline_date=date(2026, 10, 5),
            deadline_timezone=ZONE,
        )
    values.update(deadline)
    events = tuple(
        FollowUpEvent(kind=kind, object_text=object_text, evidence=MOVE, **values)
        for object_text in objects
        if values["deadline_precision"] != DeadlinePrecision.UNRESOLVED
    )
    return make_analysis(
        category="information",
        action_required=False,
        action_text=None,
        events=events,
        follow_up=kind if len(events) <= 1 else FollowUpKind.NONE,
        follow_up_evidence=MOVE if len(events) <= 1 else None,
        **values,
    )


def planned(
    message: NormalizedMessage, analysis: MessageAnalysis | None, row_id: int | None = None
) -> PlannedMessage:
    return PlannedMessage(
        ranked=RankedMessage(message=message, score=20),
        message_row_id=row_id,
        request=None,
        input_hash=None,
        outcome=AnalysisOutcome.ANALYZED,
        analysis=analysis,
    )


async def rows(session: AsyncSession) -> list[tuple[int, str, str]]:
    result = await session.execute(
        select(ActionProposalTable.action_id, ActionProposalTable.kind, ActionProposalTable.state)
        .order_by(ActionProposalTable.id)
        .execution_options(populate_existing=True)
    )
    return list(result.tuples())


async def count(session: AsyncSession) -> int:
    return (await session.scalar(select(func.count()).select_from(ActionProposalTable))) or 0


async def scene(
    session: AsyncSession, service: ProposalService, kind: FollowUpKind, **fields: Any
) -> tuple[AccountTable, str, NormalizedMessage]:
    """One open action from a Monday email, and a Wednesday reply in its thread proposing
    ``kind``."""
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    public_id = await action(session, owner, [source], **{**FRIDAY, **fields})
    reply = email("reply")
    row_id = await cache(session, owner, reply)
    assert await service.derive(owner, [planned(reply, signal(kind), row_id)], ZONE) == 1
    return owner, public_id, reply


async def only(service: ProposalService) -> int:
    (proposal,) = await service.pending()
    return proposal.id


# Deriving


async def test_a_new_deadline_is_proposed_with_its_target_and_the_email_s_snapshot(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.NEW_DEADLINE)
    before = await ActionService(session).get(public_id)

    (proposal,) = await service.pending()

    assert (proposal.action_public_id, proposal.action_title) == (public_id, "Send the deck")
    assert (proposal.kind, proposal.state) == (FollowUpKind.NEW_DEADLINE, ProposalState.PENDING)
    assert (proposal.deadline_precision, proposal.deadline_date, proposal.deadline_text) == (
        DeadlinePrecision.DATE,
        date(2026, 10, 5),
        "next Monday",
    )
    # One working day before Monday.
    assert (proposal.suggested_target_date, proposal.target_reason) == (
        date(2026, 10, 2),
        TargetReason.WORKING_DAY_BEFORE,
    )
    assert (proposal.evidence, proposal.provider_message_id, proposal.subject) == (
        MOVE,
        "reply",
        "Re: reply",
    )
    assert (proposal.sender_address, proposal.received_at_utc) == ("sam@example.com", REPLY_AT)
    assert proposal.created_at_utc == NOW
    # Deriving never changes the action.
    after = await ActionService(session).get(public_id)
    assert (after.revision, after.updated_at_utc, after.target_date) == (
        before.revision,
        before.updated_at_utc,
        before.target_date,
    )
    assert [item.id for item in after.proposals] == [proposal.id]


async def test_only_live_open_actions_whose_thread_the_email_continues_get_proposals(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    other = await account(session, "gmail-2")
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    await cache(session, other, email("theirs", at=SOURCE_AT, owner="gmail-2"))
    await cache(session, owner, email("elsewhere", thread="budget", at=SOURCE_AT))
    await cache(session, owner, email("later", at=REPLY_AT + timedelta(hours=1)))
    reply = email("reply")
    row_id = await cache(session, owner, reply)
    kept = await action(session, owner, [source])
    await action(session, owner, [source], status="completed")
    await action(session, owner, [source], deleted=True)
    await action(session, owner, [email("elsewhere", thread="budget")])
    await action(
        session, other, [email("theirs", owner="gmail-2")]
    )  # Same thread ID, another account.
    await action(session, owner, [email("later"), source])  # Its latest source is newer.
    await action(session, owner, [source, reply])  # The email already belongs to it.

    created = await service.derive(
        owner,
        [
            planned(reply, signal(FollowUpKind.CANCELLED), row_id),
            planned(email("later", at=REPLY_AT + timedelta(hours=1)), make_analysis()),
        ],
        ZONE,
    )

    assert created == 1
    assert [proposal.action_public_id for proposal in await service.pending()] == [kept]


SOON = {"deadline_text": "soon", "deadline_precision": "unresolved"}


@pytest.mark.parametrize(
    ("current", "proposed"),
    [
        (FRIDAY, {"deadline_text": "Friday", "deadline_date": date(2026, 10, 2)}),
        (
            SOON,
            {
                "deadline_text": "soon",
                "deadline_precision": DeadlinePrecision.UNRESOLVED,
                "deadline_date": None,
                "deadline_timezone": None,
            },
        ),
    ],
    ids=["same-day", "same-words"],
)
async def test_a_new_deadline_equal_to_the_action_s_proposes_nothing(
    session: AsyncSession,
    service: ProposalService,
    current: dict[str, Any],
    proposed: dict[str, Any],
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    await action(session, owner, [source], **current)
    reply = email("reply")
    row_id = await cache(session, owner, reply)
    same = signal(FollowUpKind.NEW_DEADLINE, **proposed)

    assert await service.derive(owner, [planned(reply, same, row_id)], ZONE) == 0
    assert await count(session) == 0
    if current is SOON:  # Unresolved changes are review-only.
        moved = signal(FollowUpKind.NEW_DEADLINE, **{**proposed, "deadline_text": "later"})
        assert await service.derive(owner, [planned(reply, moved, row_id)], ZONE) == 0


async def test_three_grounded_targets_instead_of_urgency_fanout(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    undated = await action(session, owner, [source])
    late = await action(session, owner, [source], title="Invoice", target_date=date(2026, 10, 9))
    soon = await action(session, owner, [source], title="Budget", target_date=date(2026, 10, 1))
    later = await action(session, owner, [source], title="Minutes", target_date=date(2026, 10, 20))
    reply = email("reply")
    row_id = await cache(session, owner, reply)

    created = await service.derive(
        owner,
        [
            planned(
                reply,
                signal(FollowUpKind.DELIVERED, objects=("Invoice", "Budget", "Minutes")),
                row_id,
            )
        ],
        ZONE,
    )

    assert created == MAX_PROPOSALS_PER_EMAIL == 3
    proposed = {proposal.action_public_id for proposal in await service.pending()}
    assert proposed == {soon, late, later}
    assert undated not in proposed


@pytest.mark.parametrize(
    "aliases",
    [
        ["gmail-1@example.com", "alias@example.org"],
        ["Alias@Example.org"],  # An alias list that lacks the primary address.
    ],
)
async def test_the_owner_s_own_messages_propose_nothing(
    session: AsyncSession, service: ProposalService, aliases: list[str]
) -> None:
    owner = await account(session)
    owner.account_addresses = aliases
    await session.commit()
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    await action(session, owner, [source])
    reply = email("reply")

    def from_address(key: str, address: str) -> NormalizedMessage:
        sender = EmailContact(name="Me", address=address)
        return reply.model_copy(update={"provider_message_id": key, "sender": sender})

    own = [
        reply.model_copy(update={"provider_message_id": "sent", "is_sent": True}),
        from_address("primary", " GMAIL-1@Example.COM "),
        from_address("alias", "alias@example.org"),
    ]
    signals = FollowUpKind.CANCELLED

    assert await service.derive(owner, [planned(m, signal(signals)) for m in own], ZONE) == 0
    assert await count(session) == 0
    # A message from anyone else still proposes, so the rule is about the sender only.
    assert await service.derive(owner, [planned(reply, signal(signals))], ZONE) == 1


async def test_the_cap_is_exact_across_apply_dismiss_and_closing(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    # Four open actions in one thread, most urgent first.
    first, second, third, fourth = [
        await action(
            session, owner, [source], title=f"Report A{day}", target_date=date(2026, 10, day)
        )
        for day in (1, 2, 3, 4)
    ]
    reply = email("reply")
    row_id = await cache(session, owner, reply)
    items = [
        planned(
            reply,
            signal(FollowUpKind.NEW_DEADLINE, objects=("Report A1", "Report A2", "Report A3")),
            row_id,
        )
    ]

    assert await service.derive(owner, items, ZONE) == 3
    by_action = {proposal.action_public_id: proposal.id for proposal in await service.pending()}
    assert set(by_action) == {first, second, third}

    # A new deadline leaves the action open and makes the email one of its sources, so the
    # first action stops being a candidate; the fourth must not take its place.
    await service.apply(by_action[first], 1)
    items = [planned(reply, signal(FollowUpKind.NEW_DEADLINE, objects=("Report A4",)), row_id)]
    assert await service.derive(owner, items, ZONE) == 0
    # Nor does dismissing one, or completing another, free a slot.
    await service.dismiss(by_action[second])
    await ActionService(session).complete(third, 1)
    assert await service.derive(owner, items, ZONE) == 0

    assert len(await rows(session)) == MAX_PROPOSALS_PER_EMAIL
    assert fourth not in {proposal.action_public_id for proposal in await service.pending()}
    # A later email has its own three slots: the open actions it continues, here three (the
    # third was completed).
    other = email("other", at=REPLY_AT + timedelta(hours=1))
    other_id = await cache(session, owner, other)
    later = signal(
        FollowUpKind.NEW_DEADLINE,
        objects=("Report A1", "Report A2", "Report A4"),
        deadline_text="the 12th",
        deadline_date=date(2026, 10, 12),
    )
    assert await service.derive(owner, [planned(other, later, other_id)], ZONE) == 3


async def test_a_same_deadline_action_uses_no_slot(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    monday: dict[str, Any] = {
        "deadline_text": "next Monday",
        "deadline_precision": "date",
        "deadline_date": date(2026, 10, 5),
        "deadline_timezone": ZONE,
    }
    await action(session, owner, [source], target_date=date(2026, 10, 1), **monday)
    others = [
        await action(
            session, owner, [source], title=f"Report A{day}", target_date=date(2026, 10, day)
        )
        for day in (2, 3, 4)
    ]
    reply = email("reply")
    row_id = await cache(session, owner, reply)

    created = await service.derive(
        owner,
        [
            planned(
                reply,
                signal(FollowUpKind.NEW_DEADLINE, objects=("Report A2", "Report A3", "Report A4")),
                row_id,
            )
        ],
        ZONE,
    )

    assert created == MAX_PROPOSALS_PER_EMAIL
    assert {proposal.action_public_id for proposal in await service.pending()} == set(others)


async def test_deriving_again_changes_nothing_and_dismissed_proposals_never_return(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, reply = await scene(session, service, FollowUpKind.CANCELLED)
    again = [planned(reply, signal(FollowUpKind.CANCELLED))]

    assert await service.derive(owner, again, ZONE) == 0
    await service.dismiss(await only(service))
    assert await service.derive(owner, again, ZONE) == 0
    assert [state for _, _, state in await rows(session)] == ["dismissed"]


async def test_a_newer_signal_replaces_a_pending_proposal_of_another_kind_only(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, reply = await scene(session, service, FollowUpKind.CANCELLED)

    assert await service.derive(owner, [planned(reply, signal(FollowUpKind.DELIVERED))], ZONE) == 1
    assert [(kind, state) for _, kind, state in await rows(session)] == [
        ("cancelled", "pending"),
        ("delivered", "pending"),
    ]

    await service.dismiss(await only(service))
    assert await service.derive(owner, [planned(reply, signal(FollowUpKind.CANCELLED))], ZONE) == 0
    assert await service.pending() == ()
    # The dismissed one is the owner's decision and stays.
    assert [(kind, state) for _, kind, state in await rows(session)] == [
        ("cancelled", "pending"),
        ("delivered", "dismissed"),
    ]


async def test_messages_without_a_signal_or_a_thread_propose_nothing(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    await action(session, owner, [source])
    quiet = make_analysis()

    items = [
        planned(email("quiet"), quiet),
        planned(email("unanalyzed"), None),
        planned(email("threadless", thread=None), signal(FollowUpKind.CANCELLED)),
    ]

    assert await service.derive(owner, items, ZONE) == 0
    assert await service.derive(owner, [], ZONE) == 0


async def test_a_cached_analysis_proposes_like_a_new_one(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    public_id = await action(session, owner, [source])
    reply = email("reply")
    row_id = await cache(session, owner, reply)
    stored = await AnalysisRepository(session).upsert_analysis(
        message_id=row_id,
        input_hash="hash",
        provider="groq",
        model="model",
        prompt_version="prompt",
        schema_version="7",
        analysis=signal(FollowUpKind.DELIVERED),
    )
    await session.commit()
    cached = AnalysisRepository.to_domain(stored, message_key="key")
    item = planned(reply, cached, row_id)
    item.outcome = AnalysisOutcome.REUSED

    assert (cached.follow_up, cached.follow_up_evidence) == (FollowUpKind.DELIVERED, MOVE)
    assert await service.derive(owner, [item], ZONE) == 1
    assert (await service.pending())[0].action_public_id == public_id


# Applying


async def test_applying_a_new_deadline_moves_a_target_the_owner_never_changed(
    session: AsyncSession, service: ProposalService, clock: Clock
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.NEW_DEADLINE)
    proposal_id = await only(service)
    clock.now = NOW + timedelta(hours=1)

    applied = await service.apply(proposal_id, 1)

    assert (applied.revision, applied.updated_at_utc) == (2, clock.now)
    assert (await service.get(proposal_id)).action_revision == 2  # Loaded after the change.
    assert (applied.deadline_text, applied.deadline_date) == ("next Monday", date(2026, 10, 5))
    assert (applied.suggested_target_date, applied.target_date) == (
        date(2026, 10, 2),
        date(2026, 10, 2),
    )
    assert applied.status is ActionStatus.OPEN
    assert [(source.provider_message_id, source.available) for source in applied.sources] == [
        ("source", True),
        ("reply", True),
    ]
    assert applied.proposals == ()
    unchanged(applied)
    decided = await service.get(proposal_id)
    assert decided.state is ProposalState.APPLIED


def unchanged(action: Action) -> None:
    """Applying never touches the owner's title, notes, steps or ownership."""
    assert (action.title, action.notes, action.ownership) == (
        "Send the deck",
        "Ask Sam first.",
        ActionOwnership.WAITING_FOR,
    )
    assert [step.text for step in action.steps] == ["Collect the figures"]


async def test_applying_a_new_deadline_keeps_a_target_the_owner_set(
    session: AsyncSession, service: ProposalService
) -> None:
    _, _, _ = await scene(
        session, service, FollowUpKind.NEW_DEADLINE, target_date=date(2026, 9, 30)
    )

    applied = await service.apply(await only(service), 1)

    assert applied.suggested_target_date == date(2026, 10, 2)
    assert applied.target_date == date(2026, 9, 30)


@pytest.mark.parametrize("kind", [FollowUpKind.CANCELLED, FollowUpKind.DELIVERED])
async def test_a_cancellation_or_delivery_completes_the_action(
    session: AsyncSession, service: ProposalService, kind: FollowUpKind
) -> None:
    await scene(session, service, kind)

    applied = await service.apply(await only(service), 1)

    assert (applied.status, applied.completed_at_utc, applied.revision) == (
        ActionStatus.COMPLETED,
        NOW,
        2,
    )
    assert applied.deadline_date == date(2026, 10, 2)  # Its deadline is left as it was.
    unchanged(applied)


async def test_an_email_gone_from_local_mail_becomes_a_source_from_its_snapshot(
    session: AsyncSession, service: ProposalService
) -> None:
    await scene(session, service, FollowUpKind.CANCELLED)
    await session.execute(delete(MessageTable).where(MessageTable.provider_message_id == "reply"))
    await session.commit()

    applied = await service.apply(await only(service), 1)

    source = applied.sources[-1]
    assert (source.provider_message_id, source.available, source.subject) == (
        "reply",
        False,
        "Re: reply",
    )
    snapshot = await session.scalar(
        select(ActionSourceTable.provider_thread_id).where(
            ActionSourceTable.provider_message_id == "reply"
        )
    )
    assert snapshot == "deck"


async def test_applying_is_refused_for_a_stale_or_decided_proposal_or_a_closed_action(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    proposal_id = await only(service)

    with pytest.raises(ActionConflictError, match="changed since"):
        await service.apply(proposal_id, 7)
    await ActionService(session).complete(public_id, 1)
    with pytest.raises(ActionConflictError, match="no longer open"):
        await service.get(proposal_id)
    with pytest.raises(ActionConflictError, match="no longer open"):
        await service.apply(proposal_id, 2)
    await ActionService(session).reopen(public_id, 2)
    with pytest.raises(ActionConflictError, match="changed since"):
        await service.dismiss(proposal_id)
    with pytest.raises(ActionConflictError, match="changed since"):
        await service.apply(proposal_id, 3)
    with pytest.raises(ProposalNotFoundError):
        await service.apply(999, 3)
    assert (await ActionService(session).get(public_id)).revision == 3


# Undoing, dismissing and restoring


async def test_undo_restores_the_action_and_the_proposal_in_one_revision(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.NEW_DEADLINE)
    proposal_id = await only(service)
    before = await ActionService(session).get(public_id)
    await service.apply(proposal_id, 1)

    undone = await service.undo_apply(proposal_id, 2)

    assert undone.revision == 3
    fields = ("deadline_text", "deadline_date", "suggested_target_date", "target_date", "status")
    assert [getattr(undone, name) for name in fields] == [getattr(before, name) for name in fields]
    assert undone.target_reason is TargetReason.WORKING_DAY_BEFORE
    assert [source.provider_message_id for source in undone.sources] == ["source"]
    assert [proposal.id for proposal in undone.proposals] == [proposal_id]


async def test_undo_reopens_a_completed_action(
    session: AsyncSession, service: ProposalService
) -> None:
    await scene(session, service, FollowUpKind.DELIVERED)
    proposal_id = await only(service)
    await service.apply(proposal_id, 1)

    undone = await service.undo_apply(proposal_id, 2)

    assert (undone.status, undone.completed_at_utc) == (ActionStatus.OPEN, None)


async def test_undo_is_refused_once_the_action_changed(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.NEW_DEADLINE)
    proposal_id = await only(service)
    applied = await service.apply(proposal_id, 1)
    await ActionService(session).save(
        public_id,
        2,
        ActionEdit(
            title="Send the deck",
            ownership=ActionOwnership.WAITING_FOR,
            person=None,
            effort=None,
            priority=None,
            tags=(),
            estimate_minutes=None,
            target_date=applied.target_date,
            notes="Moved.",
        ),
        [StepEdit(step_id=applied.steps[0].step_id, text="Collect the figures", done=True)],
    )

    for revision in (2, 3):
        with pytest.raises(ActionConflictError, match="unchanged update"):
            await service.undo_apply(proposal_id, revision)
    with pytest.raises(ProposalNotFoundError):
        await service.undo_apply(999, 3)


async def test_undo_keeps_a_source_the_apply_did_not_add(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, public_id, reply = await scene(session, service, FollowUpKind.CANCELLED)
    proposal_id = await only(service)
    # The owner linked the email meanwhile, so applying adds no source.
    message = await MessageRepository(session).get_by_provider_message_id(owner.id, "reply")
    assert message is not None and reply.provider_message_id == "reply"
    row = await ActionRepository(session).get_action(public_id)
    assert row is not None
    await ActionRepository(session).add_source(row.id, message, owner)
    await session.commit()
    await service.apply(proposal_id, 1)

    undone = await service.undo_apply(proposal_id, 2)

    assert [source.provider_message_id for source in undone.sources] == ["source", "reply"]


async def test_dismiss_and_restore_change_no_action_revision(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    proposal_id = await only(service)

    await service.dismiss(proposal_id)
    await service.dismiss(proposal_id)  # Already dismissed: nothing changes.
    assert (await service.get(proposal_id)).state is ProposalState.DISMISSED
    assert await service.pending() == ()
    await service.restore(proposal_id)
    await service.restore(proposal_id)
    assert (await service.get(proposal_id)).state is ProposalState.PENDING
    assert (await ActionService(session).get(public_id)).revision == 1

    await service.apply(proposal_id, 1)
    for change in (service.dismiss, service.restore):
        with pytest.raises(ActionConflictError, match="undo it instead"):
            await change(proposal_id)
    with pytest.raises(ProposalNotFoundError):
        await service.get(999)


# Listing


async def test_pending_proposals_are_listed_by_message_for_open_actions_only(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)

    found = await service.pending_for_messages("gmail-1@example.com", ["reply", "other"])

    assert list(found) == ["reply"]
    assert [proposal.action_public_id for proposal in found["reply"]] == [public_id]
    # Each carries the action's revision as loaded: what applying it will need.
    assert [proposal.action_revision for proposal in found["reply"]] == [1]
    assert [proposal.action_revision for proposal in await service.pending()] == [1]
    assert await service.pending_for_messages("gmail-2@example.com", ["reply"]) == {}
    await ActionService(session).complete(public_id, 1)
    assert await service.pending_for_messages("gmail-1@example.com", ["reply"]) == {}
    assert await service.pending() == ()
    with pytest.raises(ValueError):
        await service.pending(0)


@pytest.mark.parametrize("kind", [FollowUpKind.NEW_DEADLINE, FollowUpKind.CANCELLED])
async def test_applying_and_undoing_keep_the_owner_s_estimate(
    session: AsyncSession, service: ProposalService, kind: FollowUpKind
) -> None:
    _, _, _ = await scene(session, service, kind, estimate_minutes=90)
    proposal_id = await only(service)

    applied = await service.apply(proposal_id, 1)
    undone = await service.undo_apply(proposal_id, 2)

    assert (applied.estimate_minutes, undone.estimate_minutes) == (90, 90)


async def test_a_completing_proposal_moves_a_repeating_task_on(
    session: AsyncSession, service: ProposalService, clock: Clock
) -> None:
    """Completed by a cancellation, a repeating task's next occurrence is made, and undoing
    the proposal withdraws it while it is untouched."""
    owner, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    actions = ActionService(session, clock=clock)
    before = await actions.get(public_id)
    edit = ActionEdit(
        title=before.title,
        ownership=before.ownership,
        person=before.person,
        priority=None,
        tags=(),
        effort=before.effort,
        estimate_minutes=None,
        target_date=date(2026, 10, 1),
        notes="",
    )
    daily = RepeatRule(frequency=RepeatFrequency.DAILY)
    repeating = await actions.save(public_id, before.revision, edit, None, RepeatEdit(rule=daily))
    assert await service.pending() == ()  # The edit invalidated the original proposal.
    reply = email("further", at=REPLY_AT + timedelta(hours=1))
    row_id = await cache(session, owner, reply)
    assert (
        await service.derive(owner, [planned(reply, signal(FollowUpKind.CANCELLED), row_id)], ZONE)
        == 1
    )
    proposal_id = await only(service)

    applied = await service.apply(proposal_id, repeating.revision)

    assert applied.status is ActionStatus.COMPLETED
    assert len((await actions.history(public_id)).completions) == 1
    (following,) = await actions.list_actions(ActionFilter.WAITING)
    assert following.target_date == date(2026, 10, 2)
    assert following.sources == ()  # A later occurrence is the owner's own task.
    await service.undo_apply(proposal_id, applied.revision)
    assert (await actions.history(public_id)).completions == ()
    assert [action.public_id for action in await actions.list_actions(ActionFilter.WAITING)] == [
        public_id
    ]


# Deadlines the owner set (B06)

OWNER_FRIDAY: dict[str, Any] = {**FRIDAY, "deadline_text": None, "deadline_origin": "owner"}


async def test_a_new_deadline_over_the_owner_s_says_so_and_undo_brings_theirs_back(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, public_id, reply = await scene(
        session, service, FollowUpKind.NEW_DEADLINE, **OWNER_FRIDAY
    )
    (proposal,) = await service.pending()
    assert proposal.replaces_owner_deadline
    by_message = await service.pending_for_messages("gmail-1@example.com", ["reply"])
    assert [item.replaces_owner_deadline for item in by_message["reply"]] == [True]
    assert (await service.get(proposal.id)).replaces_owner_deadline

    applied = await service.apply(proposal.id, 1)

    assert (applied.deadline_origin, applied.deadline_date) == (
        DeadlineOrigin.EMAIL,
        date(2026, 10, 5),
    )
    undone = await service.undo_apply(proposal.id, applied.revision)
    assert (undone.deadline_origin, undone.deadline_date, undone.deadline_text) == (
        DeadlineOrigin.OWNER,
        date(2026, 10, 2),
        None,
    )
    (pending,) = await service.pending()
    assert pending.replaces_owner_deadline


async def test_a_new_deadline_over_the_email_s_does_not_say_it_replaces_the_owner_s(
    session: AsyncSession, service: ProposalService
) -> None:
    await scene(session, service, FollowUpKind.NEW_DEADLINE)

    (proposal,) = await service.pending()

    assert not proposal.replaces_owner_deadline


async def test_an_email_naming_the_deadline_the_owner_replaced_proposes_nothing(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    # The owner moved the email's "next Monday" to Friday.
    await action(
        session,
        owner,
        [source],
        **OWNER_FRIDAY,
        stated_deadline_text="next Monday",
        stated_deadline_precision="date",
        stated_deadline_date=date(2026, 10, 5),
        stated_deadline_timezone=ZONE,
    )
    reply = email("reply")
    row_id = await cache(session, owner, reply)

    created = await service.derive(
        owner, [planned(reply, signal(FollowUpKind.NEW_DEADLINE), row_id)], ZONE
    )

    assert created == 0
    assert await count(session) == 0


async def test_once_an_email_s_deadline_is_back_the_one_replaced_earlier_counts_again(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    # The owner replaced the email's "next Monday", then applied an email's Friday.
    await action(
        session,
        owner,
        [source],
        **FRIDAY,
        stated_deadline_text="next Monday",
        stated_deadline_precision="date",
        stated_deadline_date=date(2026, 10, 5),
        stated_deadline_timezone=ZONE,
    )
    reply = email("reply")
    row_id = await cache(session, owner, reply)

    created = await service.derive(
        owner, [planned(reply, signal(FollowUpKind.NEW_DEADLINE), row_id)], ZONE
    )

    assert created == 1  # Monday is news again: an email's Friday has replaced it since.


@pytest.mark.parametrize("dated", [True, False])
async def test_undoing_an_apply_saved_before_owner_deadlines_infers_the_email_s_origin(
    session: AsyncSession, service: ProposalService, dated: bool
) -> None:
    fields: dict[str, Any] = (
        {}
        if dated
        else {
            "deadline_text": None,
            "deadline_precision": "none",
            "deadline_date": None,
            "deadline_timezone": None,
        }
    )
    await scene(session, service, FollowUpKind.NEW_DEADLINE, **fields)
    proposal_id = await only(service)
    applied = await service.apply(proposal_id, 1)
    row = await session.get(ActionProposalTable, proposal_id)
    assert row is not None and row.previous_json is not None
    row.previous_json = {k: v for k, v in row.previous_json.items() if k != "deadline_origin"}
    await session.commit()

    undone = await service.undo_apply(proposal_id, applied.revision)

    assert undone.deadline_origin is (DeadlineOrigin.EMAIL if dated else None)
    assert undone.deadline_date == (date(2026, 10, 2) if dated else None)


@pytest.mark.parametrize("kind", [FollowUpKind.NEW_DEADLINE, FollowUpKind.CANCELLED])
async def test_applying_and_undoing_leave_the_owner_s_own_fields_alone(
    session: AsyncSession, service: ProposalService, kind: FollowUpKind
) -> None:
    """A proposal changes only the deadline, target date and status: never the title, notes,
    steps, ownership, person or priority."""
    _, public_id, _ = await scene(
        session, service, kind, priority="high", person="Sam", person_key="sam"
    )
    actions = ActionService(session)
    before = await actions.get(public_id)
    assert before is not None
    proposal_id = await only(service)

    applied = await service.apply(proposal_id, before.revision)
    undone = await service.undo_apply(proposal_id, applied.revision)

    def own(action: Action) -> tuple[object, ...]:
        return (
            action.title,
            action.notes,
            action.ownership,
            action.person,
            action.priority,
            action.tags,
            action.waiting_since_utc,
            action.repeat,
            action.effort,
            [(step.text, step.done) for step in action.steps],
        )

    assert own(applied) == own(before) == own(undone)
    assert (before.person, before.priority) == ("Sam", ActionPriority.HIGH)


WINDOW = DayWindow(
    local_date=date(2026, 9, 30),
    timezone_name=ZONE,
    start_utc=datetime(2026, 9, 30, 4, tzinfo=UTC),
    end_utc=datetime(2026, 10, 1, 4, tzinfo=UTC),
)
COVERAGE = DigestCoverage(
    sync_complete=True,
    shortlisted=1,
    analyzed=1,
    reused=0,
    failed=0,
    skipped=0,
    input_tokens=1,
    output_tokens=1,
    ai_provider="fake",
    ai_model="fake",
)


async def queued(
    session: AsyncSession, service: ProposalService
) -> tuple[AccountTable, str, PlannedMessage, ProposalBasis]:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    public_id = await action(session, owner, [source])
    reply = email("later")
    key = await cache(session, owner, reply)
    await ConsentRepository(session).grant(owner.id, "fake", "1", NOW)
    await session.commit()
    basis = await service.capture(owner, [reply])
    analysis = signal(FollowUpKind.CANCELLED)
    saved = await AnalysisRepository(session).upsert_analysis(
        key, "hash", "fake", "fake", "9", "9", analysis
    )
    item = planned(reply, analysis, key)
    item.analysis_row_id = saved.id
    await DigestService(session).save(
        account_id=owner.id,
        account_email=owner.email_address,
        window=WINDOW,
        messages=[item],
        coverage=COVERAGE,
        basis=basis,
    )
    return owner, public_id, item, basis


async def test_job_replays_once_and_never_replays_an_overwritten_generation(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, item, original = await queued(session, service)
    next_basis = await service.capture(owner, [item.ranked.message])
    await DigestService(session).save(
        account_id=owner.id,
        account_email=owner.email_address,
        window=WINDOW,
        messages=[item],
        coverage=COVERAGE,
        basis=next_basis,
    )
    assert await service.retry(owner, generation=original.generation) == 0
    assert await service.retry(owner, WINDOW.local_date, generation=next_basis.generation) == 1
    assert await service.retry(owner) == 0
    row = await DigestRepository(session).get_by_account_and_date(owner.id, WINDOW.local_date)
    assert row is not None and row.derivation_state == "complete"
    assert row.derivation_json == {"version": 1, "attempts": 1}
    assert len(await service.pending()) == 1


async def test_job_failure_rolls_back_and_is_recoverable_without_provider_calls(
    session: AsyncSession, service: ProposalService, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, _, _, basis = await queued(session, service)
    owner_id = owner.id
    original = service._derive

    async def interrupted(*args: Any, **kwargs: Any) -> int:
        await original(*args, **kwargs)
        await session.flush()
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patched:
        patched.setattr(service, "_derive", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            await service.retry(owner, generation=basis.generation)
    row = await DigestRepository(session).get_by_account_and_date(owner_id, WINDOW.local_date)
    assert row is not None and row.derivation_state == "failed"
    assert await count(session) == 0
    await session.refresh(owner)
    assert await ProposalService(session).retry(owner) == 1
    assert row.derivation_json == {"version": 1, "attempts": 2}


@pytest.mark.parametrize(
    "change", ["output", "input", "legacy_job", "edit", "new_reply", "consent", "missing"]
)
async def test_job_rejects_stale_support(
    session: AsyncSession, service: ProposalService, change: str
) -> None:
    owner, public_id, item, _ = await queued(session, service)
    assert item.message_row_id is not None and item.analysis is not None
    if change in {"output", "input"}:
        await AnalysisRepository(session).upsert_analysis(
            item.message_row_id,
            "hash" if change == "output" else "changed",
            "fake",
            "fake",
            "9",
            "9",
            item.analysis,
        )
    elif change == "legacy_job":
        message = await session.get(MessageTable, item.message_row_id)
        assert message is not None
        message.proposal_generation = None
        message.latest_analysis_id = None
    elif change == "edit":
        await ActionService(session).complete(public_id, 1)
    elif change == "new_reply":
        await cache(session, owner, email("unreviewed", at=NOW))
    elif change == "missing":
        await session.execute(delete(MessageTable).where(MessageTable.id == item.message_row_id))
    else:
        grants = ConsentRepository(session)
        await grants.revoke_all(owner.id, "fake", NOW)
        await grants.grant(owner.id, "fake", "1", NOW)
    await session.commit()
    with pytest.raises(StaleBasisError):
        await service.retry(owner)
    assert await count(session) == 0


async def test_job_replays_only_the_last_digest_to_select_a_cached_reply(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, item, original = await queued(session, service)
    later = await service.capture(owner, [item.ranked.message])
    tomorrow = timedelta(days=1)
    item.outcome = AnalysisOutcome.REUSED
    await DigestService(session).save(
        account_id=owner.id,
        account_email=owner.email_address,
        window=DayWindow(
            local_date=WINDOW.local_date + tomorrow,
            timezone_name=ZONE,
            start_utc=WINDOW.start_utc + tomorrow,
            end_utc=WINDOW.end_utc + tomorrow,
        ),
        messages=[item],
        coverage=COVERAGE.model_copy(update={"analyzed": 0, "reused": 1}),
        basis=later,
    )
    with pytest.raises(StaleBasisError):
        await service.retry(owner, generation=original.generation)
    await session.refresh(owner)
    assert await service.retry(owner, generation=later.generation) == 1


@pytest.mark.parametrize("competitor", ["analysis", "digest"])
async def test_stale_publication_cannot_take_back_a_concurrent_selection(
    session: AsyncSession, database: Database, service: ProposalService, competitor: str
) -> None:
    owner, _, item, original = await queued(session, service)
    assert item.message_row_id is not None and item.analysis is not None
    owner_id = owner.id
    stale = await service.capture(owner, [item.ranked.message])
    async with database.session() as other:
        if competitor == "analysis":
            await AnalysisRepository(other).upsert_analysis(
                item.message_row_id, "changed", "fake", "fake", "9", "9", item.analysis
            )
            await other.commit()
            expected = original.generation
        else:
            latest = await ProposalService(other).capture(owner, [item.ranked.message])
            await DigestService(other).save(
                account_id=owner_id,
                account_email=owner.email_address,
                window=WINDOW,
                messages=[item],
                coverage=COVERAGE,
                basis=latest,
            )
            expected = latest.generation
    with pytest.raises(OperationStopped):
        await DigestService(session).save(
            account_id=owner_id,
            account_email=owner.email_address,
            window=WINDOW,
            messages=[item],
            coverage=COVERAGE,
            basis=stale,
        )
    digest = await DigestRepository(session).get_by_account_and_date(owner_id, WINDOW.local_date)
    assert digest is not None and digest.generation == expected
    await session.refresh(owner)
    if competitor == "analysis":
        with pytest.raises(StaleBasisError):
            await service.retry(owner)
    else:
        assert await service.retry(owner) == 1


async def test_skipped_thread_does_not_block_included_reply(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, item, _ = await queued(session, service)
    await set_coverage(session, owner.id, ["other"], complete=False)
    await session.commit()
    basis = await service.capture(owner, [item.ranked.message, email("skipped", thread="other")])
    assert not basis.threads["other"].complete
    await DigestService(session).save(
        account_id=owner.id,
        account_email=owner.email_address,
        window=WINDOW,
        messages=[item],
        coverage=COVERAGE,
        basis=basis,
    )
    assert await service.retry(owner) == 1


async def test_cancelled_save_preserves_last_good_generation(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, item, basis = await queued(session, service)
    owner_id = owner.id
    newer = await service.capture(owner, [item.ranked.message])

    async def stopped() -> bool:
        return False

    with pytest.raises(OperationStopped):
        await DigestService(session).save(
            account_id=owner.id,
            account_email=owner.email_address,
            window=WINDOW,
            messages=[item],
            coverage=COVERAGE,
            basis=newer,
            allowed=stopped,
        )
    row = await DigestRepository(session).get_by_account_and_date(owner_id, WINDOW.local_date)
    assert row is not None and row.generation == basis.generation


async def test_later_reply_holds_pending_until_verified_neutral_and_duplicate_is_noop(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    proposal_id = await only(service)
    later = email("newer", at=NOW)
    row_id = await cache(session, owner, later)
    assert not await service.pending()
    assert not (await ActionService(session).get(public_id)).proposals
    assert not await service.pending_for_messages(owner.email_address, ["reply"])
    with pytest.raises(ActionConflictError):
        await service.apply(proposal_id, 1)
    await session.refresh(owner)
    await service.derive(owner, [planned(later, make_analysis(), row_id)], ZONE)
    assert await only(service) == proposal_id
    await cache(session, owner, later)
    assert await only(service) == proposal_id


@pytest.mark.parametrize("change", ["discard", "coverage", "retracted", "correction", "tie"])
async def test_stale_sources_are_unavailable_in_every_view(
    session: AsyncSession, service: ProposalService, change: str
) -> None:
    owner, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    proposal_id = await only(service)
    if change == "discard":
        await MessageRepository(session).confirm_discard(owner.id, ["reply"])
        await session.commit()
    elif change == "coverage":
        await set_coverage(session, owner.id, ["deck"], complete=False)
        await session.commit()
    else:
        later = email("further", at=REPLY_AT if change == "tie" else NOW)
        key = await cache(session, owner, later)
        analysis = (
            make_analysis(review_reason=FollowUpReview.RETRACTED)
            if change == "retracted"
            else signal(FollowUpKind.NEW_DEADLINE)
        )
        await service.derive(owner, [planned(later, analysis, key)], ZONE)
    visible = await service.pending()
    assert len(visible) == int(change == "correction")
    assert all(p.id != proposal_id for p in visible)
    assert not await service.pending_for_messages(owner.email_address, ["reply"])
    assert all(p.id != proposal_id for p in (await ActionService(session).get(public_id)).proposals)
    with pytest.raises(ActionConflictError):
        await service.apply(proposal_id, 1)


async def test_plural_events_retain_independent_decisions(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    slides, budget, report, invoice = [
        await action(session, owner, [source], title=title)
        for title in ("Prepare slides", "Prepare budget", "Prepare report", "Prepare invoice")
    ]
    reply = email("two")
    key = await cache(session, owner, reply)
    cancel = FollowUpEvent(
        kind=FollowUpKind.CANCELLED, object_text="slides", evidence="Cancel the slides"
    )
    move = FollowUpEvent(
        kind=FollowUpKind.NEW_DEADLINE,
        object_text="budget",
        evidence="due January 11, 2027",
        deadline_text="January 11, 2027",
        deadline_precision=DeadlinePrecision.DATE,
        deadline_date=date(2027, 1, 11),
        deadline_timezone=ZONE,
    )
    both = make_analysis(events=(cancel, move), evidence="only")
    stored = await AnalysisRepository(session).upsert_analysis(
        key, "hash", "fake", "fake", "9", "9", both
    )
    await session.commit()
    item = planned(reply, AnalysisRepository.to_domain(stored, "two"), key)
    item.analysis_row_id = stored.id
    assert await service.derive(owner, [item], ZONE) == 2
    proposals = {p.action_public_id: p for p in await service.pending()}
    assert set(proposals) == {slides, budget}
    applied = await service.apply(proposals[budget].id, 1)
    assert applied.deadline_date == date(2027, 1, 11)
    await service.dismiss(proposals[slides].id)
    await service.undo_apply(proposals[budget].id, applied.revision)
    assert await only(service) == proposals[budget].id
    assert await service.derive(owner, [item], ZONE) == 0
    for public_id in (report, invoice, slides):
        assert (await ActionService(session).get(public_id)).revision == 1


async def test_two_sessions_racing_to_apply_or_decline_reach_one_decision(
    database: Database, session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    key = await only(service)
    first = await session.get(ActionProposalTable, key)
    assert first is not None
    async with database.session() as other:
        second = await other.get(ActionProposalTable, key)
        assert second is not None
        results = await asyncio.gather(
            service.apply(key, 1), ProposalService(other).dismiss(key), return_exceptions=True
        )
    assert sum(isinstance(item, ActionConflictError) for item in results) == 1
    decision = await service.get(key)
    actual = await ActionService(session).get(public_id)
    assert (decision.state, actual.revision) in {
        (ProposalState.APPLIED, 2),
        (ProposalState.DISMISSED, 1),
    }


async def test_replaced_output_stays_invalid_after_cache_eviction(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, item, _ = await queued(session, service)
    assert item.message_row_id is not None and item.analysis is not None
    assert await service.retry(owner) == 1
    proposal_id = await only(service)
    await AnalysisRepository(session).upsert_analysis(
        item.message_row_id, "hash", "fake", "fake", "9", "9", item.analysis
    )
    await session.commit()
    assert not await service.pending()
    await session.execute(delete(MessageTable).where(MessageTable.id == item.message_row_id))
    await session.commit()
    assert not await service.pending()
    with pytest.raises(ActionConflictError):
        await service.apply(proposal_id, 1)


async def test_an_older_reply_processed_last_cannot_replace_a_newer_instruction(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, _ = await scene(session, service, FollowUpKind.CANCELLED)
    newer = await only(service)
    early = email("early", at=REPLY_AT - timedelta(hours=1))
    key = await cache(session, owner, early)
    await service.derive(owner, [planned(early, signal(FollowUpKind.NEW_DEADLINE), key)], ZONE)
    assert await only(service) == newer


@pytest.mark.parametrize("confirmation_first", [False, True])
@pytest.mark.parametrize("tie", [False, True])
async def test_confirmation_without_a_proposal_still_overrides_earlier_changes(
    database: Database,
    session: AsyncSession,
    service: ProposalService,
    confirmation_first: bool,
    tie: bool,
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    deck = await action(session, owner, [source], **FRIDAY)
    budget = await action(session, owner, [source], title="Submit the budget", **FRIDAY)
    confirmation = email("confirmed", at=REPLY_AT if tie else NOW)
    friday = signal(
        FollowUpKind.NEW_DEADLINE, deadline_date=FRIDAY["deadline_date"], deadline_text="Friday"
    )
    original = email("original")
    monday = signal(FollowUpKind.NEW_DEADLINE, objects=("deck", "budget"))
    changes = [(original, monday), (confirmation, friday)]
    stale_id = None
    for message, analysis in reversed(changes) if confirmation_first else changes:
        key = await cache(session, owner, message)
        item = planned(message, analysis, key)
        await service.derive(owner, [item], ZONE)
        if message is confirmation:
            assert await service.derive(owner, [item], ZONE) == 0
            # An ordinary eviction cannot turn the earlier instruction back on.
            await session.execute(delete(MessageTable).where(MessageTable.id == key))
            await session.commit()
        elif not confirmation_first:
            stale_id = next(p.id for p in await service.pending() if p.action_public_id == deck)

    async with database.session() as reopened:
        fresh = ProposalService(reopened)
        assert [p.action_public_id for p in await fresh.pending()] == [budget]
        if stale_id is not None:
            with pytest.raises(ActionConflictError):
                await fresh.apply(stale_id, 1)
        # The next genuinely newer instruction for the deck remains eligible.
        next_reply = email("next", at=NOW + timedelta(hours=1))
        row_id = await cache(reopened, owner, next_reply)
        later = planned(next_reply, signal(FollowUpKind.NEW_DEADLINE), row_id)
        assert await fresh.derive(owner, [later], ZONE) == 1
        assert {p.action_public_id for p in await fresh.pending()} == {deck, budget}


async def test_reused_provider_id_across_accounts_never_overwrites_the_other_scope(
    session: AsyncSession, service: ProposalService
) -> None:
    _, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    original = await only(service)
    other = await account(session, "gmail-2")
    original_source = email("another-source", at=SOURCE_AT, owner="gmail-2")
    source_id = await cache(session, other, original_source)
    linked = await session.get(MessageTable, source_id)
    task = await ActionRepository(session).get_action(public_id)
    assert linked is not None and task is not None
    await ActionRepository(session).add_source(task.id, linked, other)
    reply = email("reply", owner="gmail-2")
    reply_id = await cache(session, other, reply)
    assert (
        await service.derive(
            other, [planned(reply, signal(FollowUpKind.CANCELLED), reply_id)], ZONE
        )
        == 0
    )
    assert not await service.pending_for_messages(other.email_address, ["reply"])
    assert await only(service) == original


async def test_stale_alias_or_account_removal_disables_the_snapshot(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, _ = await scene(session, service, FollowUpKind.CANCELLED)
    key = await only(service)
    owner.account_addresses = [" SAM@Example.com "]
    await session.commit()
    assert not await service.pending()
    owner.account_addresses = []
    await session.commit()
    assert await only(service) == key
    await AccountRepository(session).delete_by_id(owner.id)
    await session.commit()
    assert not await service.pending()
    with pytest.raises(ActionConflictError):
        await service.apply(key, 1)


async def test_lost_thread_coverage_never_releases_another_unread_hold(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, _ = await scene(session, service, FollowUpKind.CANCELLED)
    key = await only(service)
    await set_coverage(session, owner.id, ["deck"], complete=False)
    await session.commit()
    assert not await service.pending()
    later = email("newer", at=NOW)
    message_id = await cache(session, owner, later)
    await set_coverage(session, owner.id, ["deck"], complete=True)
    await session.commit()
    assert not await service.pending()
    await service.derive(owner, [planned(later, make_analysis(), message_id)], ZONE)
    assert await only(service) == key


async def test_preview_and_carried_membership_leave_recoverable_generation_untouched(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, _, basis = await queued(session, service)
    digests = DigestService(session)
    first = await digests.carried(owner.id, WINDOW.local_date)
    assert first == (("later",), frozenset())
    assert (
        await digests.preview(
            account_email=owner.email_address, window=WINDOW, generated_at=NOW, messages=[]
        )
        is None
    )
    additional = email("other", thread="unrelated", at=NOW)
    key = await cache(session, owner, additional)
    quiet = make_analysis()
    saved = await AnalysisRepository(session).upsert_analysis(
        key, "another-hash", "fake", "fake", "9", "9", quiet
    )
    item = planned(additional, quiet, key)
    item.analysis_row_id = saved.id
    preview = await digests.preview(
        account_email=owner.email_address,
        window=WINDOW,
        generated_at=NOW,
        messages=[item],
        outside_ids=frozenset({"other"}),
    )
    assert preview is not None
    assert [entry.message_key for entry in preview.items] == ["other"]
    assert await digests.carried(owner.id, WINDOW.local_date) == first
    assert await service.retry(owner, generation=basis.generation) == 1


async def test_pending_job_cannot_cross_preference_revisions(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, _, basis = await queued(session, service)
    assert basis.preferences_revision == 0
    prefs = PreferencesService(session)
    await prefs.save(PreferencesEdit(excluded_senders=("@example.com",)), 0)
    await prefs.reset()
    with pytest.raises(StaleBasisError):
        await service.retry(owner)
    assert await count(session) == 0


@pytest.mark.parametrize("rule", ["@example.com", "SAM@example.com"])
async def test_exclusion_after_derivation_hides_every_view_and_refuses_apply(
    session: AsyncSession, service: ProposalService, rule: str
) -> None:
    owner, public_id, _ = await scene(session, service, FollowUpKind.CANCELLED)
    proposal_id = await only(service)
    await PreferencesService(session).save(PreferencesEdit(excluded_senders=(rule,)), 0)
    assert not await service.pending()
    assert not await service.pending_for_messages(owner.email_address, ["reply"])
    assert not (await ActionService(session).get(public_id)).proposals
    ignored = email("ignored", at=NOW)
    assert (
        await service.derive(owner, [planned(ignored, signal(FollowUpKind.CANCELLED))], ZONE) == 0
    )
    with pytest.raises(ActionConflictError):
        await service.apply(proposal_id, 1)


async def test_retraction_precedes_late_arrival_even_after_eviction(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    await action(session, owner, [source])
    message = email("withdraw", at=NOW)
    key = await cache(session, owner, message)
    withdrawn = make_analysis(review_reason=FollowUpReview.RETRACTED)
    await service.derive(owner, [planned(message, withdrawn, key)], ZONE)
    await session.execute(delete(MessageTable).where(MessageTable.id == key))
    await session.commit()
    for minutes, expected in [(-1, 0), (0, 0), (1, 1)]:
        reply = email(str(minutes), at=NOW + timedelta(minutes=minutes))
        key = await cache(session, owner, reply)
        item = planned(reply, signal(FollowUpKind.CANCELLED), key)
        assert await service.derive(owner, [item], ZONE) == expected
    assert [p.provider_message_id for p in await service.pending()] == ["1"]


async def test_alias_added_after_display_blocks_every_view_and_decision(
    session: AsyncSession, service: ProposalService
) -> None:
    owner = await account(session)
    source = email("source", at=SOURCE_AT)
    await cache(session, owner, source)
    public_id = await action(session, owner, [source])
    reply = email("reply").model_copy(
        update={"sender": EmailContact(address="Owner@M\u00dcNICH.example")}
    )
    key = await cache(session, owner, reply)
    await service.derive(owner, [planned(reply, signal(FollowUpKind.CANCELLED), key)], ZONE)
    old = await only(service)
    owner.account_addresses = ["owner@m\u00fcnich.example"]
    await session.commit()
    assert not await service.pending()
    assert not await service.pending_for_messages(owner.email_address, ["reply"])
    assert not (await ActionService(session).get(public_id)).proposals
    with pytest.raises(ActionConflictError):
        await service.apply(old, 1)


async def test_conflicting_reanalysis_holds_an_unchanged_event(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, reply = await scene(
        session, service, FollowUpKind.CANCELLED, title="Send the deck and budget"
    )
    old = await only(service)
    cancellation = signal(FollowUpKind.CANCELLED)
    change = signal(FollowUpKind.NEW_DEADLINE, objects=("budget",))
    conflict = make_analysis(events=cancellation.events + change.events)
    assert await service.derive(owner, [planned(reply, conflict)], ZONE) == 0
    await reconcile_support(session, owner, "deck", SOURCE_AT, {"reply"}, frozenset())
    await session.commit()
    assert not await service.pending()
    with pytest.raises(ActionConflictError):
        await service.apply(old, 1)
    await session.refresh(owner)
    assert await service.derive(owner, [planned(reply, cancellation)], ZONE) == 0
    assert await only(service) == old


async def test_revalidated_equivalent_deadline_has_fresh_identity_and_evidence(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, reply = await scene(session, service, FollowUpKind.NEW_DEADLINE)
    old = await only(service)
    (event,) = signal(FollowUpKind.NEW_DEADLINE).events
    shorter = event.model_copy(update={"evidence": "next Monday"})
    item = planned(reply, make_analysis(events=(shorter,)))
    assert await service.derive(owner, [item], ZONE) == 1
    (current,) = await service.pending()
    assert current.id != old and current.evidence == "next Monday" and current.object_text == "deck"
    assert await count(session) == 1
    with pytest.raises(ProposalNotFoundError):
        await service.apply(old, 1)


async def test_new_generation_holds_previous_offer_until_matching_finishes(
    session: AsyncSession, service: ProposalService
) -> None:
    owner, _, item, _ = await queued(session, service)
    assert await service.retry(owner) == 1
    old = await only(service)
    basis = await service.capture(owner, [item.ranked.message])
    await DigestService(session).save(
        account_id=owner.id,
        account_email=owner.email_address,
        window=WINDOW,
        messages=[item],
        coverage=COVERAGE,
        basis=basis,
    )
    with pytest.raises(ActionConflictError):
        await service.apply(old, 1)
    await session.refresh(owner)
    assert await service.retry(owner) == 0
    assert await only(service) == old
