"""Compatible references share one owner decision. Disagreement still needs review."""

from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.actions import ActionStatus, ProposalState
from mailbrief.domain.analysis import FollowUpCandidate, FollowUpKind
from mailbrief.services.actions import ActionService
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.tables import ActionProposalTable
from tests.integration import test_brief_replay as replay
from tests.integration.test_reanalysis import CASE, generate
from tests.unit.services.test_supported_events import BUDGET, CANCEL

INVOICE = CASE["initial_tasks"][0] | {"id": "invoice", "title": "Pay invoice INV-76"}
SLIDES = CASE["initial_tasks"][1]
NAME = CANCEL.model_copy(update={"object_text": "invoice", "evidence": "Cancel the invoice"})
NUMBER = CANCEL.model_copy(update={"object_text": "INV-76", "evidence": "Cancel INV-76"})
REQUEST = "Cancel the invoice. Cancel INV-76. Thanks for your help with this matter."


def predict(monkeypatch: pytest.MonkeyPatch, *events: FollowUpCandidate) -> None:
    monkeypatch.setattr(replay, "candidates", lambda body: list(events))


@pytest.mark.parametrize("reverse", [False, True])
async def test_repeat_keeps_one_decision_and_an_independent_task(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    _, ids = await replay.seed(session, [INVOICE, SLIDES])
    body = REQUEST + " Cancel the slides."
    events = (NUMBER, NAME) if reverse else (NAME, NUMBER)
    predict(monkeypatch, *events, CANCEL)
    result = await generate(session, body, "1")
    assert result.proposals_created == 2
    assert result.digest and not result.digest.items[0].clarification
    proposals = ProposalService(session)
    offers = {p.action_public_id: p for p in await proposals.pending()}
    invoice, slides = offers[ids["invoice"]], offers[ids["slides"]]
    assert invoice.evidence == NAME.evidence
    row = await session.get(ActionProposalTable, invoice.id)
    assert row and row.repeat_keys and len(row.repeat_keys) == 1
    assert len(row.repeat_keys[0]) == 64
    await proposals.dismiss(slides.id)
    applied = await proposals.apply(invoice.id, invoice.action_revision)
    assert applied.status is ActionStatus.COMPLETED
    async with AsyncSession(bind=session.bind, expire_on_commit=False) as fresh:
        warm = await generate(fresh, body, "1")
        assert warm.stats.preflight_hits == 1 and warm.proposals_created == 0
        reopened = ProposalService(fresh)
        assert not await reopened.pending()
        restored = await reopened.undo_apply(invoice.id, applied.revision)
        assert restored.status is ActionStatus.OPEN
        assert [p.id for p in await reopened.pending()] == [invoice.id]
        assert (await reopened.get(slides.id)).state is ProposalState.DISMISSED
        assert (await ActionService(fresh).get(ids["slides"])).revision == 1


@pytest.mark.parametrize("dismiss", [False, True])
async def test_alternate_reference_never_moves_to_a_new_task_after_a_decision(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, dismiss: bool
) -> None:
    await replay.seed(session, [INVOICE])
    predict(monkeypatch, NAME, NUMBER)
    await generate(session, REQUEST, "1")
    proposals = ProposalService(session)
    (offer,) = await proposals.pending()
    if dismiss:
        await proposals.dismiss(offer.id)
        await ActionService(session).complete(offer.action_public_id, offer.action_revision)
    else:
        await proposals.apply(offer.id, offer.action_revision)
    async with AsyncSession(bind=session.bind, expire_on_commit=False) as fresh:
        _, ids = await replay.seed(fresh, [INVOICE | {"id": "other", "title": "File INV-76"}])
        warm = await generate(fresh, REQUEST, "1")
        assert warm.stats.preflight_hits == 1 and warm.proposals_created == 0
        assert not await ProposalService(fresh).pending()
        assert (await ActionService(fresh).get(ids["other"])).revision == 1


async def test_identical_deadline_references_survive_reordering_and_a_shared_quote(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await replay.seed(session, [INVOICE])
    body = "The invoice is due January 11, 2027. INV-76 is due January 11, 2027."
    name = BUDGET.model_copy(update={"object_text": "invoice"})
    number = BUDGET.model_copy(update={"object_text": "INV-76"})
    predict(monkeypatch, name, number)
    assert (await generate(session, body, "1")).proposals_created == 1
    proposals = ProposalService(session)
    (offer,) = await proposals.pending()
    predict(monkeypatch, number, name)
    changed = await generate(session, body + " Thanks for checking.", "2")
    assert changed.stats.unique_sent == 1 and changed.proposals_created == 0
    assert [p.id for p in await proposals.pending()] == [offer.id]
    applied = await proposals.apply(offer.id, offer.action_revision)
    assert applied.deadline_date == date(2027, 1, 11)


@pytest.mark.parametrize("conflict", ["kind", "date", "clock", "two tasks"])
async def test_only_the_contested_task_is_withheld(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, conflict: str
) -> None:
    tasks = [INVOICE, SLIDES]
    if conflict == "two tasks":
        tasks.append(INVOICE | {"id": "other", "title": "Pay invoice INV-77"})
    _, ids = await replay.seed(session, tasks)
    first = BUDGET.model_copy(update={"object_text": "invoice"})
    body = "The invoice is due January 11, 2027. "
    if conflict == "two tasks":
        body, first, second = REQUEST, NAME, NUMBER
    elif conflict == "kind":
        body += "Cancel INV-76."
        second = NUMBER
    else:
        phrase = "January 12, 2027" if conflict == "date" else "January 11, 2027 at 5 PM"
        body += f"INV-76 is due {phrase}."
        second = FollowUpCandidate(
            kind=FollowUpKind.NEW_DEADLINE,
            object_text="INV-76",
            evidence=f"due {phrase}",
            deadline_text=phrase,
        )
    predict(monkeypatch, first, second, CANCEL)
    result = await generate(session, body + " Cancel the slides. Thanks for checking.", "1")
    assert result.proposals_created == 1
    (remaining,) = await ProposalService(session).pending()
    assert remaining.action_public_id == ids["slides"]
    assert result.digest and result.digest.items[0].clarification
    assert (await ActionService(session).get(ids["invoice"])).revision == 1


@pytest.mark.parametrize("reverse", [False, True])
async def test_two_quotes_for_the_same_object_can_agree(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    await replay.seed(session, [INVOICE])
    other = NAME.model_copy(update={"evidence": "invoice is cancelled"})
    predict(monkeypatch, *((other, NAME) if reverse else (NAME, other)))
    body = "Cancel the invoice. The invoice is cancelled. Thanks."
    result = await generate(session, body, "1")
    assert result.proposals_created == 1
    assert result.digest and not result.digest.items[0].clarification
    service = ProposalService(session)
    (proposal,) = await service.pending()
    predict(monkeypatch, *((NAME, other) if reverse else (other, NAME)))
    assert (await generate(session, body + " Thanks again.", "2")).proposals_created == 0
    assert [p.id for p in await service.pending()] == [proposal.id]


@pytest.mark.parametrize("other", ["invoice", "payment"])
async def test_a_third_reference_cannot_override_conflicting_instructions(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    await replay.seed(session, [INVOICE | {"title": "Approve invoice payment INV-76"}])
    move = BUDGET.model_copy(update={"object_text": other})
    predict(monkeypatch, NAME, NUMBER, move)
    body = REQUEST + f" The {other} is due January 11, 2027."
    for warm in (False, True):
        result = await generate(session, body, "1")
        assert result.stats.preflight_hits == int(warm)
        assert result.proposals_created == 0
        assert result.digest and result.digest.items[0].clarification
        assert not await ProposalService(session).pending()


async def test_a_repeated_object_conflict_does_not_hide_an_independent_task(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = await replay.seed(session, [INVOICE, SLIDES])
    move = BUDGET.model_copy(update={"object_text": "invoice"})
    predict(monkeypatch, NAME, move, CANCEL)
    body = "Cancel the invoice. The invoice is due January 11, 2027. Cancel the slides."
    assert (await generate(session, body, "1")).proposals_created == 1
    (remaining,) = await ProposalService(session).pending()
    assert remaining.action_public_id == ids["slides"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_short_message_cannot_drop_a_conflict_to_fit_the_quote_budget(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    await replay.seed(session, [INVOICE])
    cancel = NAME.model_copy(update={"evidence": "Cancel invoice"})
    move = FollowUpCandidate(
        kind=FollowUpKind.NEW_DEADLINE,
        object_text="INV-76",
        evidence="due 2027-01-11",
        deadline_text="2027-01-11",
    )
    predict(monkeypatch, *((move, cancel) if reverse else (cancel, move)))
    body = "Cancel invoice. INV-76 due 2027-01-11."
    result = await generate(session, body, "1")
    assert result.proposals_created == 0
    assert result.digest and result.digest.items[0].clarification
    assert not await ProposalService(session).pending()


@pytest.mark.parametrize("keep_number", [False, True])
async def test_rematching_one_reference_does_not_forget_its_peer(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, keep_number: bool
) -> None:
    await replay.seed(session, [INVOICE])
    predict(monkeypatch, NAME, NUMBER)
    await generate(session, REQUEST, "1")
    predict(monkeypatch, NUMBER if keep_number else NAME)
    await generate(session, REQUEST + " Thanks.", "2")
    service = ProposalService(session)
    (proposal,) = await service.pending()
    await service.apply(proposal.id, proposal.action_revision)
    title = "Forward invoice" if keep_number else "File INV-76"
    await replay.seed(session, [INVOICE | {"id": "other", "title": title}])
    predict(monkeypatch, NAME, NUMBER)
    result = await generate(session, REQUEST, "3")
    assert result.proposals_created == 0
    assert not await service.pending()
