"""One instruction needs one object, one live clause and independently verified support."""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import (
    FollowUpCandidate,
    FollowUpEvent,
    FollowUpKind,
    FollowUpReview,
    MessageAnalysis,
)
from mailbrief.domain.bodies import BodySource, MessageBody
from mailbrief.services.analysis import validate_candidate
from mailbrief.services.bodies import prepare_body
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.database import Database
from mailbrief.storage.tables import MessageTable
from mailbrief.text.clauses import TaskCandidate, match_task, matching_task_ids
from tests.unit.services import test_proposals as proposals
from tests.unit.services.ai_fakes import good_candidate
from tests.unit.services.test_analysis_service import make_request

CANCEL = FollowUpCandidate(
    kind=FollowUpKind.CANCELLED, object_text="slides", evidence="Cancel the slides"
)
BUDGET = FollowUpCandidate(
    kind=FollowUpKind.NEW_DEADLINE,
    object_text="budget",
    evidence="due January 11, 2027",
    deadline_text="January 11, 2027",
    deadline_date="2027-01-11",
)
RECEIVED = datetime(2027, 1, 5, 4, 58, tzinfo=UTC)  # 23:58 on Jan 4 in Toronto.


def analyze(body: str, *events: FollowUpCandidate, general: str | None = None) -> MessageAnalysis:
    request = make_request(body_text=body, received_at_utc=RECEIVED, subject="Cancel the slides")
    raw = good_candidate(request, events=events, evidence=general or body[:40])
    return validate_candidate(raw, request)


def test_short_cancellation_reserves_event_before_general_quote() -> None:
    result = analyze("Please cancel the slides.", CANCEL)
    (event,) = result.events
    assert len(result.evidence) == 2
    assert len(event.evidence) == 17
    assert event.kind is result.follow_up is FollowUpKind.CANCELLED
    assert result.review_reason is None
    assert (
        match_task(
            event,
            [
                TaskCandidate(i, "Prepare Alpha " + title, "mine")
                for i, title in enumerate(("budget", "invoice", "report", "slides"))
            ],
        )
        == 3
    )


def test_two_events_fit_the_63_character_message_and_keep_separate_dates() -> None:
    body = "Cancel the slides only. The budget is now due January 11, 2027."
    result = analyze(body, CANCEL, BUDGET, general="only")
    assert len(body) == 63
    slides, budget = result.events
    assert slides.kind is FollowUpKind.CANCELLED and slides.deadline_date is None
    assert budget.deadline_date == date(2027, 1, 11) and result.deadline_date is None
    assert budget.object_text == "budget" and budget.evidence == "due January 11, 2027"
    total = (
        len(result.evidence) + len(slides.evidence) + len(budget.object_text) + len(budget.evidence)
    )
    assert total == 47
    assert result.follow_up is FollowUpKind.NONE and result.follow_up_evidence is None
    assert MessageAnalysis.model_validate_json(result.model_dump_json()) == result


def test_long_event_quotes_can_be_reduced_to_separate_exact_spans() -> None:
    body = "Cancel the slides only. The budget is now due January 11, 2027."
    result = analyze(
        body,
        CANCEL.model_copy(update={"evidence": "Cancel the slides only."}),
        BUDGET.model_copy(update={"evidence": "The budget is now due January 11, 2027."}),
    )
    assert len(result.events) == 2
    for event in result.events:
        assert event.evidence in body and event.object_text in body
    assert (
        sum(len(e.evidence) + len(e.object_text) for e in result.events) + len(result.evidence)
        <= 50
    )


def test_exact_event_span_can_share_the_general_quote() -> None:
    result = analyze("Please cancel the slides.", CANCEL, general="cancel the slides")
    assert result.events[0].evidence == result.evidence == "cancel the slides"


async def test_compact_object_and_quote_survive_message_eviction(
    session: AsyncSession, database: Database
) -> None:
    owner = await proposals.account(session)
    source = proposals.email("source", at=proposals.SOURCE_AT)
    await proposals.cache(session, owner, source)
    await proposals.action(session, owner, [source], title="Prepare slides")
    reply = proposals.email("reply")
    key = await proposals.cache(session, owner, reply)
    result = analyze("Cancel the slides.", CANCEL)
    item = proposals.planned(reply, result, key)
    assert await ProposalService(session).derive(owner, [item], proposals.ZONE) == 1
    await session.execute(delete(MessageTable).where(MessageTable.id == key))
    await session.commit()
    async with database.session() as reopened:
        (proposal,) = await ProposalService(reopened).pending()
        assert (proposal.evidence, proposal.object_text) == ("Cancel", "slides")


def test_deadline_evidence_cannot_silently_omit_a_stated_timezone() -> None:
    event = BUDGET.model_copy(
        update={
            "deadline_text": "tomorrow at 5 PM",
            "deadline_date": None,
            "evidence": "due tomorrow at 5 PM",
        }
    )
    result = analyze("The budget is due tomorrow at 5 PM PST. Thanks for the update.", event)
    assert not result.events


@pytest.mark.parametrize(
    "body",
    [
        "Please do not cancel the slides.",
        "You mustn't cancel the slides.",
        "You shouldn’t cancel the slides.",
        "We are unable to cancel the slides.",
        "We refuse to cancel the slides.",
        "I tried to cancel the slides.",
        "I failed to cancel the slides.",
        "Cancel the slides once the client approves.",
        "Cancel the slides when the replacement arrives.",
        "When the client approves,\ncancel the slides.",
        "Please cancel the slides. Actually, keep the slides.",
        "Cancel the slides. Please ignore that.",
        "Cancel the slides. Actually we still need them.",
        "Please refrain from asking to cancel the slides.",
        "If the client pulls out, cancel the slides. No decision yet.",
        "If the client pulls out,\ncancel the slides. No decision yet.",
        "Maybe we'll cancel the slides. No decision yet.",
        "Please do NOT cancel the slides. Cancel the slides.",
        "No changes. Keep the original plan.\n\n> Please cancel the slides.",
        "No change.\n----- Forwarded message -----\nCancel the slides.",
        "On Thursday, Alex wrote:\nCancel the slides.",
        'He wrote "Cancel the slides".',
        "Should I cancel the slides?",
        "No change to plans, keep working.",
        "Cancel the slides and the budget.",
        "Cancel the slides. The slides are now due January 11, 2027.",
    ],
)
def test_rejects_negated_quoted_conditional_ambiguous_and_subject_only(body: str) -> None:
    result = analyze(body, CANCEL)
    assert result.events == ()
    assert result.review_reason is not None


def test_retractions_are_distinct_from_unrelated_neutral_replies() -> None:
    result = analyze("Ignore my last email. We still want the slides on January 8, 2027.")
    assert result.review_reason is FollowUpReview.RETRACTED
    assert analyze("Lunch is at noon.").review_reason is None
    assert (
        analyze("Please disregard our previous message!").review_reason is FollowUpReview.RETRACTED
    )
    assert analyze("Scratch that.").review_reason is FollowUpReview.AMBIGUOUS
    scoped = analyze("Ignore my last email about parking.")
    assert scoped.review_reason is FollowUpReview.AMBIGUOUS


@pytest.mark.parametrize(
    "intro",
    [
        "Do not ignore my last email.",
        "Don't disregard the previous reply.",
        "Should I ignore my last email?",
        "If you agree, ignore my earlier email.",
        "Never mind the parking arrangements.",
    ],
)
def test_only_explicit_prior_message_retractions_retire_earlier_proposals(intro: str) -> None:
    assert analyze(intro).review_reason is not FollowUpReview.RETRACTED
    result = analyze(f"{intro} The budget is now due January 11, 2027.", BUDGET)
    assert result.review_reason is None
    assert result.events[0].deadline_date == date(2027, 1, 11)


@pytest.mark.parametrize(("prefix", "limit"), [("", 25), ("", 29), ("x" * 3973 + ". ", 4000)])
def test_truncated_conditions_cannot_turn_into_commands(prefix: str, limit: int) -> None:
    original = f"{prefix}Please cancel the slides if the customer backs out. No decision yet."
    prepared = prepare_body(
        MessageBody(provider_message_id="reply", text=original, source=BodySource.PLAIN),
        subject="Slides",
        limit=limit,
    )
    assert prepared.truncated and "cancel the slides" in prepared.text
    request = make_request(body_text=prepared.text, body_truncated=True, received_at_utc=RECEIVED)
    candidate = good_candidate(request, events=(CANCEL,), evidence="cancel the slides")
    result = validate_candidate(candidate, request)
    assert not result.events and result.review_reason is FollowUpReview.AMBIGUOUS


@pytest.mark.parametrize(
    ("body", "wrong_object"),
    [
        ("The budget is fine, the report is due January 11, 2027.", "budget"),
        ("Keep the slides unchanged\nThe budget is now due January 11, 2027.", "slides"),
        ("The slides are fine\nThe budget is now due January 11, 2027.", "slides"),
        ("The slides look good – the budget is due January 11, 2027.", "slides"),
        ("The slides look good - the budget is due January 11, 2027.", "slides"),
    ],
)
def test_deadline_cannot_move_to_an_object_in_another_clause(body: str, wrong_object: str) -> None:
    event = BUDGET.model_copy(update={"object_text": wrong_object})
    result = analyze(body, event)
    assert not result.events
    assert result.review_reason is FollowUpReview.AMBIGUOUS


def test_matching_object_and_predicate_after_a_greeting_or_separate_statement() -> None:
    assert analyze("Hi,\nPlease cancel the slides.", CANCEL).events
    (budget,) = analyze("The slides are fine, the budget is due January 11, 2027.", BUDGET).events
    assert budget.deadline_date == date(2027, 1, 11)
    assert analyze(
        "Keep the slides unchanged\nThe budget is now due January 11, 2027.", BUDGET
    ).events == (budget,)


@pytest.mark.parametrize("clock", ["5", "5 p.m.", "noon", "midnight", "5:30 p.m.", "5:30 p. m."])
def test_unparsed_time_must_not_be_lost_or_misread_as_morning(clock: str) -> None:
    assert not analyze(f"The budget is due January 11, 2027 at {clock}. Thanks.", BUDGET).events
    phrase = f"tomorrow at {clock}"
    quoted = BUDGET.model_copy(
        update={"deadline_text": phrase, "deadline_date": None, "evidence": f"due {phrase}"}
    )
    assert not analyze(f"The budget is due {phrase} instead. Thanks.", quoted).events


def test_no_ambiguous_object_or_unsupported_delivery() -> None:
    raw = CANCEL.model_copy(update={"object_text": "that one", "evidence": "cancel that one"})
    assert analyze("Please cancel that one.", raw).review_reason is FollowUpReview.AMBIGUOUS
    assert not analyze(
        "Cancel the slides.", CANCEL.model_copy(update={"kind": FollowUpKind.DELIVERED})
    ).events
    assert not analyze(
        "Cancel the slides.", CANCEL.model_copy(update={"deadline_text": "tomorrow"})
    ).events
    assert not analyze(
        "Cancel the slides.", CANCEL.model_copy(update={"evidence": "Cancel"})
    ).events
    assert not analyze("Cancel the slides already delivered.", CANCEL).events
    assert analyze("The slides are green. Cancel the slides.", CANCEL).events


def test_stored_event_tag_must_agree_with_dates_aliases_and_other_objects() -> None:
    result = analyze(
        "Cancel the slides only. The budget is now due January 11, 2027.", CANCEL, BUDGET
    )
    slides, budget = result.events
    for invalid in [
        slides.model_dump() | {"kind": "none"},
        budget.model_dump() | {"kind": "delivered"},
        budget.model_dump() | {"kind": "cancelled"},
    ]:
        with pytest.raises(ValidationError):
            FollowUpEvent.model_validate(invalid)
    invalid_parents: list[dict[str, object]] = [
        {"events": [slides, slides]},
        {"follow_up": slides.kind, "follow_up_evidence": slides.evidence},
    ]
    for invalid_parent in invalid_parents:
        with pytest.raises(ValidationError):
            MessageAnalysis.model_validate(result.model_dump() | invalid_parent)


def test_quoted_day_without_the_stated_clock_needs_review() -> None:
    raw = BUDGET.model_copy(
        update={"deadline_text": "tomorrow", "deadline_date": None, "evidence": "due tomorrow"}
    )
    assert not analyze("The budget is due tomorrow at 8 AM.", raw).events


def test_drop_wrong_date_and_wrong_object_keep_clear_changes() -> None:
    body = "Cancel the slides only. The budget is now due January 11, 2027."
    for bad in [
        BUDGET.model_copy(update={"object_text": "slides"}),
        BUDGET.model_copy(update={"deadline_date": "2027-01-12"}),
        BUDGET.model_copy(update={"deadline_time": "17:00"}),
        BUDGET.model_copy(update={"stated_timezone": "UTC"}),
        BUDGET.model_copy(update={"deadline_text": "tomorrow"}),
    ]:
        result = analyze(body, CANCEL, bad)
        assert [e.kind for e in result.events] == [FollowUpKind.CANCELLED]
        assert result.review_reason in {FollowUpReview.UNSUPPORTED, FollowUpReview.AMBIGUOUS}


def test_task_ownership_disambiguates_delivery_and_multiple_matches_abstain() -> None:
    body = "Here is the revised contract you requested. Please review it."
    raw = FollowUpCandidate(
        kind=FollowUpKind.DELIVERED,
        object_text="revised contract",
        evidence="Here is the revised contract",
    )
    (event,) = analyze(body, raw).events
    wait = TaskCandidate(8, "Receive revised contract from Lea", "waiting_for")
    review = TaskCandidate(9, "Review revised contract", "mine")
    assert match_task(event, [review, wait]) == 8
    assert match_task(event, [review]) is None
    assert match_task(event, [wait, TaskCandidate(10, "Get contract", "waiting_for")]) is None


def test_delivery_requires_a_positive_statement_of_completion() -> None:
    event = FollowUpCandidate(
        kind=FollowUpKind.DELIVERED, object_text="budget", evidence="budget done"
    )
    assert not analyze("Please get the budget done by Friday.", event).events
    assert not analyze("We need the budget done by Friday.", event).events
    completed = event.model_copy(update={"evidence": "budget is done"})
    assert not analyze("Please ensure the budget is done by Friday.", completed).events
    assert analyze("The budget is done. Thanks for your patience.", completed).events


@pytest.mark.parametrize(
    ("obj", "wrong", "right"),
    [
        ("Invoice 4", "Pay Invoice 8", "Pay Invoice 4"),
        ("Team A", "Notify Team B", "Notify Team A"),
        ("Team B", "Notify Team A", "Notify Team B"),
        ("AB-123 budget", "Send AB-123 slides", "Send AB-123 budget"),
        ("AB-123 budget", "Send AB-124 budget", "Send AB-123 budget"),
    ],
)
def test_object_labels_and_other_words_must_all_match(obj: str, wrong: str, right: str) -> None:
    candidate = CANCEL.model_copy(update={"object_text": obj, "evidence": f"cancel {obj}"})
    (event,) = analyze(f"Please cancel {obj}. Thanks for the update.", candidate).events
    unrelated = TaskCandidate(1, wrong, "mine")
    exact = TaskCandidate(2, right, "mine")
    assert match_task(event, [unrelated]) is None
    assert match_task(event, [unrelated, exact]) == 2
    assert matching_task_ids(event, [unrelated, exact, TaskCandidate(3, right, "mine")]) == {2, 3}


def test_truncated_identifier_is_rejected_before_matching() -> None:
    event = CANCEL.model_copy(update={"object_text": "INV-76", "evidence": "Cancel INV-76"})
    assert not analyze("Please cancel INV-76-3. Thanks.", event).events
    assert analyze("Please cancel INV-76. Thanks.", event).events


def test_identifier_matches_a_whole_token_and_lifetime_cap_is_bounded() -> None:
    event = FollowUpEvent(
        kind=FollowUpKind.CANCELLED, object_text="INV-76", evidence="Cancel INV-76"
    )
    assert (
        match_task(
            event,
            [
                TaskCandidate(2, "Pay INV-765", "mine"),
                TaskCandidate(3, "Pay INV-76", "mine"),
            ],
        )
        == 3
    )
    body = "Please cancel the slides."
    assert len(analyze(body, CANCEL, CANCEL).events) == 1
    assert analyze(body, *([CANCEL] * 4)).review_reason is FollowUpReview.OVER_BUDGET
    with pytest.raises(ValidationError):
        FollowUpEvent(kind=FollowUpKind.NEW_DEADLINE, object_text="slides", evidence="due soon")


@pytest.mark.parametrize(
    ("phrase", "day"),
    [
        ("tomorrow", date(2027, 1, 5)),
        ("today", date(2027, 1, 4)),
        ("2027-01-11", date(2027, 1, 11)),
        ("Friday", date(2027, 1, 8)),
        ("January 11, 2027", date(2027, 1, 11)),
        ("tomorrow at 5 PM", date(2027, 1, 5)),
    ],
)
def test_resolve_in_owner_zone_even_when_model_omits_a_date(phrase: str, day: date) -> None:
    raw = FollowUpCandidate(
        kind=FollowUpKind.NEW_DEADLINE,
        object_text="slides",
        evidence=f"due {phrase}",
        deadline_text=phrase,
    )
    (event,) = analyze(f"The slides are due {phrase} instead. Thanks for your work.", raw).events
    assert event.deadline_date == day
    if "PM" in phrase:
        assert event.deadline_at_utc == datetime(2027, 1, 5, 22, tzinfo=UTC)


@pytest.mark.parametrize(
    "phrase",
    [
        "Monday",
        "last Friday",
        "next Friday",
        "Friday the 15th",
        "after tomorrow",
        "February 30, 2027",
        "tomorrow or Friday",
        "2027-13-22",
        "tomorrow 15 PM",
        "tomorrow at 9:74",
        "eventually",
    ],
)
def test_no_guessed_deadline(phrase: str) -> None:
    raw = FollowUpCandidate(
        kind=FollowUpKind.NEW_DEADLINE,
        object_text="slides",
        evidence=f"due {phrase}",
        deadline_text=phrase,
    )
    assert not analyze(f"The slides are now due {phrase} instead.", raw).events


@pytest.mark.parametrize("quote", ["2027-01-04", "from 2027-01-04 to Jan 12"])
def test_old_date_is_not_the_destination_of_a_move(quote: str) -> None:
    body = "The budget deadline moved from 2027-01-04 to Jan 12"
    raw = BUDGET.model_copy(
        update={"evidence": body, "deadline_text": quote, "deadline_date": None}
    )
    assert not analyze(f"{body}. Thanks very much for checking.", raw).events


@pytest.mark.parametrize(
    ("actual", "quoted", "zone"),
    [
        ("5:30 p. m.", "5:30", None),
        ("5 PM UTC+2", "5 PM UTC+2", "UTC"),
        ("5 PM UTC+2", "5 PM UTC", "UTC"),
        ("5 PM UTC-05:00", "5 PM UTC", "UTC"),
        ("5 PM UTC", "5 PM", None),
    ],
)
def test_no_partial_zone_or_meridian(actual: str, quoted: str, zone: str | None) -> None:
    phrase = f"tomorrow at {quoted}"
    raw = FollowUpCandidate(
        kind=FollowUpKind.NEW_DEADLINE,
        object_text="budget",
        evidence=f"due {phrase}",
        deadline_text=phrase,
        stated_timezone=zone,
    )
    assert not analyze(f"The budget is now due tomorrow at {actual} instead. Thanks.", raw).events


@pytest.mark.parametrize(
    ("phrase", "zone", "instant"),
    [
        ("2027-03-14 at 02:30", None, None),
        ("2027-11-07 at 01:30", None, None),
        ("2027-03-14 at 03:30", None, datetime(2027, 3, 14, 7, 30, tzinfo=UTC)),
        ("2027-03-14 at 02:30 UTC", "UTC", datetime(2027, 3, 14, 2, 30, tzinfo=UTC)),
    ],
)
def test_follow_up_clocks_require_one_real_instant(
    phrase: str, zone: str | None, instant: datetime | None
) -> None:
    raw = FollowUpCandidate(
        kind=FollowUpKind.NEW_DEADLINE,
        object_text="budget",
        evidence=f"due {phrase}",
        deadline_text=phrase,
        stated_timezone=zone,
    )
    result = analyze(f"The budget is now due {phrase} instead. Thanks.", raw)
    if instant is None:
        assert not result.events and result.review_reason is FollowUpReview.UNSUPPORTED
    else:
        assert result.events[0].deadline_at_utc == instant
