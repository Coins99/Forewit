"""A reply can update two independent tasks. An ambiguous reply asks for review once."""

from datetime import UTC, date, datetime

from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QLabel, QPushButton, QWidget
from pytestqt.qtbot import QtBot

from mailbrief.domain.analysis import DeadlinePrecision, FollowUpKind
from mailbrief.domain.messages import EmailContact
from mailbrief.ui.brief_detail import APPLY, DISMISS, BriefDetailPane
from mailbrief.ui.hairline import HairlineFrame
from tests.factories import make_digest_item, make_proposal

TODAY = date(2027, 1, 4)
ACCOUNT = "owner@example.com"
ZONE = "America/Toronto"
SUBJECT = "Re: Alpha project"
HINT = "Which task did the sender mean? Check the message before updating a task."


def show_two_changes(pane: BriefDetailPane) -> None:
    """The 63-character example. Each proposal carries a different exact source excerpt."""
    reply = make_digest_item(
        message_key="m1",
        subject=SUBJECT,
        sender=EmailContact(name="Alex", address="alex@example.com"),
        summary="Alex cancelled the slides. The budget is now due January 11.",
        action_text=None,
        deadline_at_utc=None,
        source_url="https://mail.google.com/mail/u/0/#all/m1",
    )
    same_source: dict[str, object] = {
        "provider_message_id": reply.message_key,
        "subject": reply.subject,
        "sender_address": reply.sender.address,
        "received_at_utc": datetime(2027, 1, 4, 17, tzinfo=UTC),
        "web_link": str(reply.source_url),
    }
    slides = make_proposal(
        **same_source,
        id=19,
        action_public_id="00000000-0000-4000-8000-000000000009",
        action_title="Prepare Alpha slides",
        action_revision=7,
        kind=FollowUpKind.CANCELLED,
        evidence="Cancel the slides",
        object_text="slides",
    )
    budget = make_proposal(
        **same_source,
        id=42,
        action_public_id="00000000-0000-4000-8000-000000000012",
        action_title="Prepare Alpha budget",
        action_revision=2,
        kind=FollowUpKind.NEW_DEADLINE,
        evidence="due January 11, 2027",
        object_text="budget",
        deadline_text="January 11, 2027",
        deadline_date=date(2027, 1, 11),
        deadline_precision=DeadlinePrecision.DATE,
        deadline_timezone=ZONE,
    )
    pane.show_item(
        reply, account_email=ACCOUNT, timezone_name=ZONE, today=TODAY, proposals=(slides, budget)
    )


def labels(widget: QWidget) -> list[str]:
    return [label.text() for label in widget.findChildren(QLabel)]


def test_each_card_keeps_its_own_evidence_and_decision(qtbot: QtBot) -> None:
    pane = BriefDetailPane()
    qtbot.addWidget(pane)
    pane.resize(640, 760)
    show_two_changes(pane)
    pane.show()
    spy = QSignalSpy(pane.proposal_requested)
    slides, budget = pane.findChildren(HairlineFrame, "proposalCard")
    assert HINT not in labels(pane)
    assert labels(slides) == ["Proposes for “Prepare Alpha slides”: “Cancel the slides”"]
    assert labels(budget) == [
        "Proposes for “Prepare Alpha budget”: “due January 11, 2027” · Item “budget”"
    ]

    for card, effect in [
        (slides, "Complete it (cancelled)"),
        (budget, "Set the deadline to Mon Jan 11"),
    ]:
        apply, dismiss = card.findChildren(QPushButton)
        assert apply.isVisible() and dismiss.isVisible()
        assert (apply.text(), dismiss.text()) == (effect, "Dismiss")
        apply.click()
        dismiss.click()
    assert [spy.at(i) for i in range(spy.count())] == [
        [APPLY, 19, 7],
        [DISMISS, 19, 7],
        [APPLY, 42, 2],
        [DISMISS, 42, 2],
    ]


def test_one_ambiguous_reply_shows_one_hint_and_no_stale_buttons(qtbot: QtBot) -> None:
    pane = BriefDetailPane()
    qtbot.addWidget(pane)
    show_two_changes(pane)
    ambiguous = make_digest_item(
        message_key="m2",
        subject=SUBJECT,
        summary="Alex asks to cancel one task.",
        action_text=None,
        deadline_at_utc=None,
        evidence="cancel that one",
        clarify_target=True,
    )
    for _ in range(2):  # Refreshing the item must not append a second hint.
        pane.show_item(ambiguous, account_email=ACCOUNT, timezone_name=ZONE, today=TODAY)
        assert labels(pane).count(HINT) == 1
        assert not pane.findChildren(HairlineFrame, "proposalCard")
        assert not pane.findChildren(QPushButton, "applyProposalButton")
        assert not pane.findChildren(QPushButton, "dismissProposalButton")
    show_two_changes(pane)
    assert HINT not in labels(pane)
