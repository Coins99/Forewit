"""One instruction needs one object, one live clause and independently verified support."""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from mailbrief.domain.analysis import (
    FollowUpCandidate,
    FollowUpEvent,
    FollowUpKind,
    FollowUpReview,
    MessageAnalysis,
)
from mailbrief.services.analysis import validate_candidate
from mailbrief.text.clauses import TaskCandidate, match_task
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


@pytest.mark.parametrize(
    ("body", "wrong_object"),
    [
        ("The budget is fine, the report is due January 11, 2027.", "budget"),
        ("Keep the slides unchanged\nThe budget is now due January 11, 2027.", "slides"),
        ("The slides are fine\nThe budget is now due January 11, 2027.", "slides"),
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


@pytest.mark.parametrize("clock", ["5", "5 p.m.", "noon", "midnight", "5:30 p.m."])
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
