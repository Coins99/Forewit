"""Read-only task dialog. Never interpret quoted mail as rich text or apply it."""

from dataclasses import replace
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QWidget
from pytestqt.qtbot import QtBot

from mailbrief.domain.actions import ActionFilter
from mailbrief.domain.analysis import FollowUpKind
from mailbrief.domain.evidence import Change, Citation, DeadlineValue, TaskEvidence
from mailbrief.services.evidence import local_evidence
from mailbrief.ui.evidence_view import EvidenceDialog
from mailbrief.ui.main_window import MainWindow
from tests.factories import make_action
from tests.ui.test_actions_view import source
from tests.ui.test_workflow import FakeBackend

TASK = make_action(title="Budget", sources=(source(),))
WHEN = datetime(2027, 1, 5, 15, tzinfo=UTC)
QUOTE = Citation("reply", "alpha", WHEN, ("<b>budget</b>", "due Monday"), "https://example.org/")
PENDING = Change(FollowUpKind.NEW_DEADLINE, DeadlineValue(date(2027, 1, 11)), (QUOTE,))
VIEW = replace(
    local_evidence(TASK),
    accepted=DeadlineValue(date(2027, 1, 5)),
    coverage="checked",
    reason="Last saved thread check",
    changes=(PENDING,),
)


def labels(page: QWidget, name: str) -> list[str]:
    return [item.text() for item in page.findChildren(QLabel, name)]


def test_read_only_two_source_support(qtbot: QtBot) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    dialog = EvidenceDialog(parent)
    link = replace(QUOTE, web_link=str(source().web_link), excerpts=("agreed",))
    pair = replace(PENDING, agreement=True, sources=(QUOTE, link))
    dialog.present(replace(VIEW, changes=(pair,)), ZoneInfo("UTC"))
    assert "Agreed in mail · Review only" in labels(dialog, "evidenceCaption")
    assert "Question" in labels(dialog, "evidenceQuote")[0]
    assert "Confirmation" in labels(dialog, "evidenceQuote")[1]
    assert all(
        label.textFormat() == Qt.TextFormat.PlainText
        for label in dialog.findChildren(QLabel, "evidenceQuote")
    )
    assert len(dialog.findChildren(QPushButton, "evidenceSource")) == 1


@pytest.mark.parametrize("stale", [False, True])
async def test_open_and_invalidate(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    backend = FakeBackend()
    backend.actions = {ActionFilter.OPEN: (TASK,)}
    result: TaskEvidence = replace(VIEW, revision=2) if stale else VIEW
    monkeypatch.setattr(backend, "task_evidence", AsyncMock(return_value=result))
    window = MainWindow(backend)
    qtbot.addWidget(window)
    window.show()
    await window.initialize()
    window.actions_panel.evidence_button.click()
    assert window.task
    await window.task
    dialog = window.evidence_dialog
    assert dialog.isVisible() != stale
    if not stale:
        assert labels(dialog, "evidenceValue") == ["Open · 2027-01-05", "Deadline · 2027-01-11"]
        assert "Proposed · Not applied" in labels(dialog, "evidenceCaption")
        window._set_account("another@example.com")
        assert not dialog.isVisible()
        assert dialog.contents_area.widget() is None
    assert not backend.action_calls
