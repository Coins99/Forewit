"""Read the actual walkthrough database before, during and after an owner decision."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.actions import ActionStatus
from mailbrief.domain.analysis import FollowUpKind
from mailbrief.domain.evidence import DeadlineValue, due_tomorrow
from mailbrief.domain.messages import EmailContact
from mailbrief.domain.preferences import PreferencesEdit
from mailbrief.domain.search import SearchKind
from mailbrief.services.actions import ActionNotFoundError
from mailbrief.services.evidence import task_evidence, task_evidence_batch
from mailbrief.services.preferences import PreferencesService
from mailbrief.services.proposals import ProposalService
from mailbrief.services.search import SearchService
from mailbrief.storage.repositories import MessageRepository
from mailbrief.storage.tables import (
    ActionProposalTable,
    ActionSourceTable,
    MessageTable,
    ThreadCoverageTable,
)
from scripts.forewit_eval import walkthrough
from scripts.forewit_eval.walkthrough import NOW, OWNER, ZONE, generate, message, seed


@pytest.fixture
async def tasks(session: AsyncSession) -> dict[str, str]:
    ids = await seed(session)
    await generate(session, warm=False)
    return ids


async def test_cached_sources_require_a_positive_thread_check(session: AsyncSession) -> None:
    ids = await seed(session)
    cached = await task_evidence(session, ids["budget"], OWNER)
    assert cached.linked and cached.coverage == "partial" and not cached.can_summarize
    await generate(session, warm=False)
    assert (await task_evidence(session, ids["budget"], OWNER)).can_summarize


async def test_evidence_query_count_is_independent_of_task_count(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = [
        {**walkthrough.DISTRACTORS[0], "id": f"extra-{i}", "title": f"Other {i}"} for i in range(18)
    ]
    monkeypatch.setattr(walkthrough, "DISTRACTORS", extra)
    ids = list((await seed(session, four_tasks=True)).values())
    await generate(session, warm=False)
    connection = (await session.connection()).sync_connection
    assert connection is not None
    statements: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", count)
    try:
        pair = await task_evidence_batch(session, ids[:2], OWNER)
        small = len(statements)
        statements.clear()
        many = await task_evidence_batch(session, ids, OWNER)
        assert len(many) == 20 and len(pair) == 2
        assert 0 < len(statements) == small <= 10
    finally:
        event.remove(connection, "before_cursor_execute", count)


async def test_mail_only_search_keeps_the_mail_limit(
    session: AsyncSession, tasks: dict[str, str]
) -> None:
    result = await SearchService(session).search(
        "Alpha",
        account_email=OWNER.email_address,
        provider_account_id=OWNER.provider_account_id,
        limit=1,
        mail_only=True,
    )
    assert [hit.kind for hit in result.hits] == [SearchKind.MAIL]
    assert result.more == {SearchKind.MAIL}


async def test_saved_vs_proposed_then_applied(session: AsyncSession, tasks: dict[str, str]) -> None:
    task = tasks["budget"]
    record = await task_evidence(session, task, OWNER, reply_evidence=True)
    assert record.can_summarize
    assert record.accepted.day == date(2027, 1, 5)
    (change,) = record.changes
    assert change.kind == FollowUpKind.NEW_DEADLINE
    assert change.value.day == date(2027, 1, 11)
    assert set(change.sources[0].excerpts) == {"budget", "due January 11, 2027"}
    assert "slides" not in repr(record) and "budget" not in repr(record)
    offers = ProposalService(session, clock=lambda: NOW)
    budget = next(p for p in await offers.pending() if p.action_public_id == task)
    await offers.apply(budget.id, budget.action_revision)
    saved = await task_evidence(session, task, OWNER)
    assert saved.revision == record.revision + 1 and not saved.changes
    assert saved.accepted == change.value
    assert saved.linked[-1] == change.sources[0]
    await offers.undo_apply(budget.id, saved.revision)
    restored = await task_evidence(session, task, OWNER)
    assert restored.accepted == record.accepted and restored.changes == record.changes


async def test_isolation_and_lost_sources(session: AsyncSession, tasks: dict[str, str]) -> None:
    task = tasks["budget"]
    for identity in (None, OWNER.model_copy(update={"provider_account_id": "second"})):
        saved = await task_evidence(session, task, identity)
        assert saved.coverage == "local" and not saved.changes and not saved.linked
    links = await session.scalars(select(ActionSourceTable))
    for row in links:
        row.provider_thread_id = "some-other-thread"
    await session.commit()
    assert await task_evidence(session, task, OWNER) == saved


@pytest.mark.parametrize("broken", ['"unknown"', "not-json", "null"])
async def test_invalid_preferences_preserve_only_the_task(
    session: AsyncSession, tasks: dict[str, str], broken: str
) -> None:
    task = tasks["budget"]
    local = await task_evidence(session, task, None)
    await PreferencesService(session).reset()
    await session.execute(
        text("UPDATE owner_preferences SET excluded_senders_json=:broken"), {"broken": broken}
    )
    await session.commit()
    assert await task_evidence(session, task, OWNER) == local
    with pytest.raises(ActionNotFoundError):
        await task_evidence(session, "missing", OWNER)


@pytest.mark.parametrize("issue", ["unreviewed", "ambiguous", "retraction", "tie", "edit"])
async def test_incomplete_without_active_proposal(
    session: AsyncSession, tasks: dict[str, str], issue: str
) -> None:
    task = tasks["budget"]
    offers = ProposalService(session, clock=lambda: NOW)
    budget = next(p for p in await offers.pending() if p.action_public_id == task)
    await offers.apply(budget.id, budget.action_revision)
    assert (await task_evidence(session, task, OWNER)).can_summarize
    state = (await session.scalars(select(ThreadCoverageTable))).one()
    when = NOW if issue in {"tie", "edit"} else NOW + timedelta(seconds=1)
    if issue == "retraction":
        state.retracted_at_utc = when
    else:
        reply = message("follow-up", state.thread_id, when)
        if issue == "edit":
            reply = reply.model_copy(
                update={
                    "provider_message_id": budget.provider_message_id,
                    "provider_revision": "2",
                    "body_preview": "No, keep January 5.",
                }
            )
        (row,) = await MessageRepository(session).upsert_messages(state.account_id, [reply])
        if issue == "ambiguous":
            row.follow_up_reviewed = row.follow_up_ambiguous = True
    await session.commit()
    saved = await task_evidence(session, task, OWNER)
    assert saved.coverage == "partial" and not saved.can_summarize and not saved.changes
    assert saved.accepted.day == date(2027, 1, 11)
    if issue == "edit":
        assert all(not source.excerpts for source in saved.linked)


async def test_ignore_unrelated_own_and_excluded_replies(
    session: AsyncSession, tasks: dict[str, str]
) -> None:
    offers = ProposalService(session, clock=lambda: NOW)
    budget = next(p for p in await offers.pending() if p.action_public_id == tasks["budget"])
    await offers.apply(budget.id, budget.action_revision)
    ignored = "ignore@synthetic.invalid"
    await PreferencesService(session).save(PreferencesEdit(excluded_senders=(ignored,)), 0)
    state = (await session.scalars(select(ThreadCoverageTable))).one()
    other = message("elsewhere", "different", NOW + timedelta(minutes=1))
    affected = message("muted", state.thread_id, NOW + timedelta(seconds=1))
    rows = [
        other,
        affected.model_copy(update={"sender": EmailContact(address=ignored)}),
        affected.model_copy(
            update={
                "sender": EmailContact(address=OWNER.email_address),
                "provider_message_id": "owner",
            }
        ),
        affected.model_copy(update={"is_sent": True, "provider_message_id": "outgoing"}),
    ]
    await MessageRepository(session).upsert_messages(state.account_id, rows)
    await session.commit()
    assert (await task_evidence(session, tasks["budget"], OWNER)).can_summarize
    # Observation still holds the slides proposal. Ignoring an excluded reply
    # in the evidence reader must not override the existing per-action hold.
    held = await task_evidence(session, tasks["slides"], OWNER)
    assert held.coverage == "partial" and not held.changes


@pytest.mark.parametrize("loss", ["evicted", "changed", "partial", "hold"])
async def test_unavailable_support(session: AsyncSession, tasks: dict[str, str], loss: str) -> None:
    task = tasks["budget"]
    row = (
        await session.scalars(
            select(ActionProposalTable).where(
                ActionProposalTable.kind == FollowUpKind.NEW_DEADLINE.value
            )
        )
    ).one()
    if loss == "evicted":
        row.message_id = None
    elif loss == "changed":
        mail = await session.get(MessageTable, row.message_id)
        assert mail
        mail.conversation_id = "rethreaded"
    elif loss == "partial":
        state = (await session.scalars(select(ThreadCoverageTable))).one()
        state.complete = False
    else:
        row.blocked_by = ["unverified"]
    await session.commit()
    saved = await task_evidence(session, task, OWNER)
    assert saved.coverage == "partial" and not saved.changes
    assert saved.accepted.day == date(2027, 1, 5)


async def test_tomorrow_keeps_the_two_lists_separate(
    session: AsyncSession, tasks: dict[str, str]
) -> None:
    record = await task_evidence(session, tasks["budget"], OWNER)
    now = datetime(2027, 1, 11, 1, 0, tzinfo=UTC)
    zone = ZoneInfo(ZONE)
    timed = DeadlineValue(instant=datetime(2027, 1, 12, 3, 0, tzinfo=UTC))
    assert timed.display(zone) == "2027-01-11 22:00-05:00"
    assert record.accepted.display(zone) == "2027-01-05"
    assert DeadlineValue().display(zone) == "No deadline"
    assert DeadlineValue(unresolved=True).display(zone) == "Date unclear"
    accepted = replace(record, accepted=timed, changes=())
    report = due_tomorrow(
        (record, accepted, replace(record, status=ActionStatus.COMPLETED)), now=now, zone=zone
    )
    assert report.day == date(2027, 1, 11)
    assert report.accepted == (accepted,) and report.tentative == (record,)
