"""A second exact analysis key must not keep an outdated proposal actionable."""

import asyncio
from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.domain.actions import ActionStatus, ProposalState
from mailbrief.domain.bodies import MessageBody
from mailbrief.domain.briefs import BriefRunResult, BriefStatus
from mailbrief.domain.digests import SyncProgress, SyncStage
from mailbrief.services.actions import ActionConflictError, ActionService
from mailbrief.services.brief import compose_brief
from mailbrief.services.history import BriefHistory
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.tables import ActionProposalTable
from tests.integration.test_brief_replay import DATA, ZONE, Inference, Mail, message, seed
from tests.unit.services.test_brief_service import RecordingGate

CASE = next(case for case in DATA["cases"] if case["id"] == "two_changes")
(REPLY,) = CASE["stream"]
ORIGINAL = REPLY["text"]
CHANGED = ORIGINAL.replace("January 11", "January 12")


class RevisedMail(Mail):
    async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
        body = await super().fetch_message_body(provider_message_id)
        return body.model_copy(update={"provider_revision": self.pages[0][0].provider_revision})


async def generate(
    session: AsyncSession,
    body: str,
    revision: str,
    *,
    account: str = "A",
    zone: str = ZONE.key,
    limit: int = 4000,
) -> BriefRunResult:
    reply = message(REPLY | {"account": account}).model_copy(update={"provider_revision": revision})
    service = compose_brief(
        session,
        RevisedMail(account, [reply], {reply.provider_message_id: body}),
        Inference(),
        Settings(ai_early_reuse=True, ai_body_character_limit=limit),
        consent_gate=RecordingGate(True),
        clock=lambda: reply.received_at_utc,
    )
    result = await service.generate(tz_key=zone)
    assert result.status is BriefStatus.SAVED and result.derivation == "complete"
    return result


@pytest.mark.parametrize("body", [CHANGED, "Cancel the slides only. Nothing else has changed."])
async def test_new_input_retires_only_changed_support(session: AsyncSession, body: str) -> None:
    owner, ids = await seed(session, CASE["initial_tasks"])
    assert (await generate(session, ORIGINAL, "1")).proposals_created == 2
    service = ProposalService(session)
    original = {p.action_public_id: p for p in await service.pending()}
    budget, slides = original[ids["budget"]], original[ids["slides"]]
    changed = await generate(session, body, "2")
    assert changed.stats.unique_sent == 1
    assert [p.id for p in await service.pending()] == [slides.id]
    assert changed.digest and changed.digest.updates_need_review
    reloaded = await BriefHistory(session).get(owner.email_address, changed.digest.local_date)
    assert reloaded and reloaded.updates_need_review
    with pytest.raises(ActionConflictError):
        await service.apply(budget.id, budget.action_revision)
    for task in CASE["initial_tasks"]:
        action = await ActionService(session).get(ids[task["id"]])
        assert action.status is ActionStatus.OPEN and action.revision == task["revision"]
        assert action.deadline_date == date.fromisoformat(task["due"])
    repeated = await generate(session, body, "2")
    assert repeated.stats.preflight_hits == 1 and repeated.proposals_created == 0
    assert [p.id for p in await service.pending()] == [slides.id]


async def test_account_collision_and_new_context_preserve_prior_choices(
    session: AsyncSession,
) -> None:
    _, ids = await seed(session, CASE["initial_tasks"])
    await generate(session, ORIGINAL, "1")
    service = ProposalService(session)
    original = {p.action_public_id: p for p in await service.pending()}
    budget, slides = original[ids["budget"]], original[ids["slides"]]
    await generate(session, CHANGED, "2", account="B")
    assert {p.id for p in await service.pending()} == {slides.id, budget.id}
    await service.apply(budget.id, budget.action_revision)
    await service.dismiss(slides.id)
    await generate(session, CHANGED, "2")
    assert (await service.get(budget.id)).state is ProposalState.APPLIED
    assert (await service.get(slides.id)).state is ProposalState.DISMISSED
    assert not await service.pending()
    task = await ActionService(session).get(ids["budget"])
    assert task.deadline_date == date(2027, 1, 11)
    assert (await ActionService(session).get(ids["slides"])).status is ActionStatus.OPEN


async def test_unchanged_excerpts_survive_new_limit_but_zone_change_retires_date(
    session: AsyncSession,
) -> None:
    _, ids = await seed(session, CASE["initial_tasks"])
    await generate(session, ORIGINAL, "1")
    service = ProposalService(session)
    original = {p.action_public_id: p for p in await service.pending()}
    smaller = await generate(session, ORIGINAL, "1", limit=3500)
    assert (
        smaller.stats.hash_hits == 1 and smaller.digest and not smaller.digest.updates_need_review
    )
    assert len(await service.pending()) == 2
    moved = await generate(session, ORIGINAL, "1", zone="America/Vancouver")
    assert moved.stats.unique_sent == 1 and moved.digest and moved.digest.updates_need_review
    assert [p.id for p in await service.pending()] == [original[ids["slides"]].id]


async def test_alternate_existing_cache_key_also_retires_changed_support(
    session: AsyncSession,
) -> None:
    # A user may have analyzed a reply before tracking this thread.
    assert (await generate(session, CHANGED, "1")).proposals_created == 0
    _, ids = await seed(session, CASE["initial_tasks"])
    assert (await generate(session, ORIGINAL, "2")).proposals_created == 2
    reused = await generate(session, CHANGED, "3")
    assert reused.stats.hash_hits == 1 and reused.stats.unique_sent == 0
    assert reused.digest and reused.digest.updates_need_review
    (remaining,) = await ProposalService(session).pending()
    assert remaining.action_public_id == ids["slides"]


@pytest.mark.parametrize("same_task", [True, False])
async def test_new_offer_count_and_replay_after_applying_latest(
    session: AsyncSession, same_task: bool
) -> None:
    _, ids = await seed(session, CASE["initial_tasks"])
    first = message(REPLY | {"id": "first"})
    last = message(REPLY | {"id": "last"}).model_copy(
        update={"received_at_utc": first.received_at_utc + timedelta(minutes=5)}
    )
    texts = {
        "first": (
            "The budget is due January 12, 2027. Thank you for the update."
            if same_task
            else "Please cancel the slides. Thank you for the update."
        ),
        "last": "The budget is now due January 11, 2027. Thank you.",
    }

    async def run() -> BriefRunResult:
        service = compose_brief(
            session,
            Mail("A", [last, first], texts),
            Inference(),
            Settings(ai_early_reuse=True),
            consent_gate=RecordingGate(True),
            clock=lambda: last.received_at_utc,
        )
        return await service.generate(tz_key=ZONE.key)

    saved = await run()
    service = ProposalService(session)
    pending = {p.action_public_id: p for p in await service.pending()}
    assert saved.proposals_created == len(pending) == (1 if same_task else 2)
    latest = pending[ids["budget"]]
    assert latest.provider_message_id == "last"
    await service.apply(latest.id, latest.action_revision)
    replay = await run()
    assert replay.stats.preflight_hits == 2 and replay.proposals_created == 0
    expected = [] if same_task else [pending[ids["slides"]].id]
    assert [p.id for p in await service.pending()] == expected


async def test_cached_change_with_a_second_target_requires_clarification(
    session: AsyncSession,
) -> None:
    owner, ids = await seed(session, CASE["initial_tasks"])
    assert (await generate(session, ORIGINAL, "1")).proposals_created == 2
    service = ProposalService(session)
    before = {p.action_public_id: p for p in await service.pending()}
    original = before[ids["slides"]]
    slides = next(task for task in CASE["initial_tasks"] if task["id"] == "slides")
    await seed(session, [slides | {"id": "another", "title": "Check the slides"}])
    rerun = await generate(session, ORIGINAL, "1")
    assert rerun.digest and rerun.digest.items[0].clarify_target
    reopened = await BriefHistory(session).get(owner.email_address, rerun.digest.local_date)
    assert reopened and reopened.items[0].clarify_target
    assert [p.action_public_id for p in await service.pending()] == [ids["budget"]]
    with pytest.raises(ActionConflictError):
        await service.apply(original.id, original.action_revision)


@pytest.mark.parametrize("restore", [False, True])
async def test_fresh_brief_can_revalidate_after_edit_or_cleared_basis(
    session: AsyncSession, restore: bool
) -> None:
    _, ids = await seed(session, CASE["initial_tasks"])
    await generate(session, ORIGINAL, "1")
    service = ProposalService(session)
    original = {p.action_public_id: p for p in await service.pending()}[ids["slides"]]
    if restore:
        row = await session.get(ActionProposalTable, original.id)
        assert row is not None
        row.basis_revision = row.basis_policy = None
        await session.commit()
    else:
        await ActionService(session).add_step(
            ids["slides"], original.action_revision, "Check layout"
        )
    assert len(await service.pending()) == 1
    rerun = await generate(session, ORIGINAL, "1")
    assert rerun.coverage and rerun.coverage.reused == 1
    new = {p.action_public_id: p for p in await service.pending()}[ids["slides"]]
    assert new.id != original.id and new.kind == original.kind
    assert rerun.digest and not rerun.digest.updates_need_review


@pytest.mark.parametrize("decide", [True, False])
async def test_alternating_evidence_preserves_decisions_without_a_stale_warning(
    session: AsyncSession, decide: bool
) -> None:
    owner, ids = await seed(session, CASE["initial_tasks"])
    cancel = "Please cancel the slides. Thank you for your help with this project."
    move = "The slides are due January 12, 2027. Thank you for your help with this project."
    await generate(session, cancel, "1")
    service = ProposalService(session)
    (initial,) = await service.pending()
    changed = await generate(session, move, "2")
    assert changed.digest and not changed.digest.updates_need_review
    (replacement,) = await service.pending()
    assert replacement.action_public_id == ids["slides"] and replacement.kind != initial.kind
    if decide:
        await service.apply(replacement.id, replacement.action_revision)
        replay = await generate(session, move, "2")
        assert not await service.pending()
    else:
        replay = await generate(session, cancel, "3")
        (renewed,) = await service.pending()
        assert renewed.kind == initial.kind and renewed.id != initial.id
    assert replay.digest and not replay.digest.updates_need_review
    loaded = await BriefHistory(session).get(owner.email_address, replay.digest.local_date)
    assert loaded and not loaded.updates_need_review


async def test_conflict_committed_before_cancelled_save_blocks_stale_apply(
    session: AsyncSession,
) -> None:
    task = next(item for item in CASE["initial_tasks"] if item["id"] == "slides")
    await seed(session, [task | {"title": "Send the slides and budget"}])
    await generate(session, "Cancel the slides only. Thanks for reviewing the changes.", "1")
    proposals = ProposalService(session)
    (old,) = await proposals.pending()
    stop = asyncio.Event()

    def cancel_after_analysis(progress: SyncProgress) -> None:
        if progress.stage is SyncStage.ASSEMBLING:
            stop.set()

    reply = message(REPLY).model_copy(update={"provider_revision": "2"})
    brief = compose_brief(
        session,
        RevisedMail("A", [reply], {reply.provider_message_id: ORIGINAL}),
        Inference(),
        Settings(ai_early_reuse=True),
        consent_gate=RecordingGate(True),
        clock=lambda: reply.received_at_utc,
    )
    run = await brief.generate(tz_key=ZONE.key, cancel=stop, progress=cancel_after_analysis)
    assert stop.is_set() and run.status is BriefStatus.CANCELLED
    with pytest.raises(ActionConflictError):
        await proposals.apply(old.id, old.action_revision)
    rerun = await generate(session, ORIGINAL, "2")
    assert rerun.digest and rerun.digest.items[0].clarify_target
    assert not await proposals.pending()
