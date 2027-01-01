"""A second exact analysis key must not keep an outdated proposal actionable."""

from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.domain.actions import ActionStatus, ProposalState
from mailbrief.domain.bodies import MessageBody
from mailbrief.domain.briefs import BriefRunResult, BriefStatus
from mailbrief.services.actions import ActionConflictError, ActionService
from mailbrief.services.brief import compose_brief
from mailbrief.services.history import BriefHistory
from mailbrief.services.proposals import ProposalService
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
