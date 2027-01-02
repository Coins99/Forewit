"""The selected task, separated from changes in its mail. This dialog has no write path."""

from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QFrame, QScrollArea, QVBoxLayout, QWidget

from mailbrief.domain.analysis import FollowUpKind
from mailbrief.domain.evidence import Change, Citation, TaskEvidence
from mailbrief.ui.brief_detail import is_gmail_link
from mailbrief.ui.dialog_chrome import dialog_heading
from mailbrief.ui.hairline import HairlineFrame
from mailbrief.ui.labels import outline_button, wrap_label


def _change_text(change: Change, zone: ZoneInfo) -> str:
    if change.kind is FollowUpKind.NEW_DEADLINE:
        return f"Deadline · {change.value.display(zone)}"
    if change.kind is FollowUpKind.CANCELLED:
        return "Cancellation requested"
    return "Delivery reported"


def _open_source(link: str) -> None:
    if is_gmail_link(link):
        QDesktopServices.openUrl(QUrl(link))


def _card(layout: QVBoxLayout, title: str, text: str) -> QVBoxLayout:
    frame = HairlineFrame()
    frame.setObjectName("evidenceCard")
    frame.setAccessibleName(title)
    details = QVBoxLayout(frame)
    details.setContentsMargins(16, 14, 16, 14)
    details.setSpacing(7)
    for name, value, px in (("evidenceCaption", title, 12), ("evidenceValue", text, 16)):
        label = wrap_label(value, px=px, medium=True, tone="muted" if px == 12 else None)
        label.setObjectName(name)
        label.setAccessibleName(value)
        details.addWidget(label)
    layout.addWidget(frame)
    return details


def _source(layout: QVBoxLayout, record: Citation, zone: ZoneInfo, name: str) -> None:
    when = record.received_at_utc.astimezone(zone).isoformat(sep=" ", timespec="minutes")
    caption = f"{name} · {when}"
    if record.excerpts:
        caption += "\n" + "  ·  ".join(f"“{part}”" for part in record.excerpts)
    label = wrap_label(caption, px=13, tone="secondary")
    label.setObjectName("evidenceQuote")
    label.setAccessibleName(caption)
    layout.addWidget(label)
    if is_gmail_link(record.web_link):
        button = outline_button("Open in Gmail", "evidenceSource", accessible_name=f"Open {name}")
        button.clicked.connect(lambda: _open_source(record.web_link))
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)


class EvidenceDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("What changed?")
        self.resize(525, 536)
        layout = QVBoxLayout(self)
        dialog_heading(self, layout, "What changed?")
        self.contents_area = QScrollArea()
        self.contents_area.setObjectName("evidenceScroll")
        self.contents_area.setAccessibleName("Task and mail evidence")
        self.contents_area.setFrameShape(QFrame.Shape.NoFrame)
        self.contents_area.setWidgetResizable(True)
        layout.addWidget(self.contents_area, 1)
        close = outline_button("Close", "closeEvidence")
        close.clicked.connect(self.accept)
        close.setDefault(True)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self.finished.connect(self._forget)

    def _forget(self) -> None:
        if (old := self.contents_area.takeWidget()) is not None:
            old.deleteLater()

    def clear(self) -> None:
        if self.isVisible():
            self.reject()
        self._forget()

    def present(self, evidence: TaskEvidence, zone: ZoneInfo) -> None:
        page = QWidget()
        page.setObjectName("evidencePage")
        page.setAccessibleName(evidence.title)
        body = QVBoxLayout(page)
        body.setContentsMargins(0, 0, 6, 0)
        body.setSpacing(12)
        title = wrap_label(evidence.title, px=17, semibold=True)
        title.setObjectName("evidenceTask")
        title.setAccessibleName(evidence.title)
        body.addWidget(title)
        current = _card(
            body,
            f"Saved task · Revision {evidence.revision}",
            f"{evidence.status.value.capitalize()} · {evidence.accepted.display(zone)}",
        )
        for source in evidence.linked:
            _source(current, source, zone, "Linked email")
        for change in evidence.changes:
            label = "Agreed in mail · Review only" if change.agreement else "Proposed · Not applied"
            card = _card(body, label, _change_text(change, zone))
            for position, source in enumerate(change.sources):
                name = ("Question", "Confirmation")[position] if change.agreement else "Reply"
                _source(card, source, zone, name)
        detail = evidence.reason
        if not evidence.changes and evidence.can_summarize:
            detail = "No verified change is pending. " + detail
        note = wrap_label(detail, tone="warning" if evidence.conflict else "muted", px=12)
        note.setObjectName("evidenceCoverage")
        note.setAccessibleName(detail)
        body.addWidget(note)
        body.addStretch(1)
        self.contents_area.setWidget(page)
