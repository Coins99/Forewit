"""The owner's actions: open, waiting and completed views, as painted rows beside the
selected action's detail.

Titles come from the owner or, originally, from AI suggestions about an email, so rows are
painted with ``drawText`` only, the item text is plain, and none of it reaches a tooltip,
which Qt may render as rich text.
"""

import itertools
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final
from zoneinfo import ZoneInfo

from PySide6.QtCore import (
    QModelIndex,
    QPersistentModelIndex,
    QRect,
    QRectF,
    QSize,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QKeyEvent, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QScrollBar,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from mailbrief.domain.actions import Action, ActionFilter, ActionStatus, person_key, tag_key
from mailbrief.domain.drafts import DraftKind
from mailbrief.domain.projects import LifeArea, Project
from mailbrief.ui.action_detail import ActionDetailPane
from mailbrief.ui.action_text import (
    ActionDetails,
    action_details,
    completed_text,
    gmail_source,
    person_text,
    priority_text,
    repeat_short,
    tags_text,
    target_text,
    waited_for,
    waited_text,
)
from mailbrief.ui.brief_list import (
    CHIP_GAP,
    ROW_PAD_H,
    ROW_PAD_V,
    ROW_ROLE,
    Chip,
    ChipTone,
    elided,
    initials,
    page_detail,
    paint_chips,
    paint_lines,
    paint_selection,
    proposal_chip,
    row_height,
)
from mailbrief.ui.hairline import HairlineSplitter, hairline_pen, paint_focus_ring
from mailbrief.ui.labels import outline_button, plain_label, set_variant
from mailbrief.ui.lists import ActivatingList, clear_list
from mailbrief.ui.proposals_view import pending_proposals
from mailbrief.ui.theme import META_PX, TITLE_PX, current_tokens, ui_font, ui_metrics
from mailbrief.ui.who_text import UNNAMED_WAITING, in_sentence

__all__ = [
    "COMPLETE",
    "DELETE",
    "EDIT",
    "EVIDENCE",
    "PROPOSALS",
    "REOPEN",
    "SEEN",
    "SKIP",
    "ActionList",
    "ActionRow",
    "ActionRowDelegate",
    "ActionsPanel",
    "action_row",
    "can_reply",
    "describe",
    "gmail_source",
    "has_activity",
]

EDIT = "edit"
COMPLETE = "complete"
REOPEN = "reopen"
DELETE = "delete"
SEEN = "seen"
PROPOSALS = "proposals"
EVIDENCE = "evidence"
SKIP = "skip"
SCHEDULE = "schedule"  # Set aside time for the task on the calendar (ADR 0028).
BREAKDOWN = "breakdown"  # Ask the AI provider to propose steps for the task (ADR 0033).

NO_DATES: Final = "No target or deadline"
_TAB_NAMES = {
    ActionFilter.OPEN: "Open",
    ActionFilter.WAITING: "Waiting",
    ActionFilter.COMPLETED: "Completed",
}

_Index = QModelIndex | QPersistentModelIndex


def can_skip(action: Action) -> bool:
    """Whether Skip applies: an open occurrence of a task that still repeats."""
    return (
        action.status is ActionStatus.OPEN and action.repeat is not None and not action.repeat.ended
    )


def describe(action: Action, *, today: date, zone: ZoneInfo, now: datetime) -> str:
    """One line of plain text naming the action and what matters about it now.

    An exact deadline is shown in ``zone``, the owner's.
    """
    return describe_details(action, action_details(action, today=today, zone=zone, now=now))


def describe_details(action: Action, facts: ActionDetails) -> str:
    """``describe``, from details already worked out."""
    details: list[str] = []
    target = target_text(facts, reason=False)
    if target is not None:
        details.append(target)
    if facts.due is not None:
        details.append(f"due {facts.due}")
    if (priority := priority_text(action.priority)) is not None:
        details.append(priority)
    if facts.steps:
        details.append(f"{facts.steps_done}/{facts.steps} steps")
    if action.tags:
        details.append("tagged " + ", ".join(action.tags))
    if (repeat := repeat_short(action)) is not None:
        details.append(repeat.lower())
    who = person_text(action, unnamed=UNNAMED_WAITING if facts.waiting else None)
    if who is not None:
        waited = waited_for(facts)
        details.append(in_sentence(who) + ("" if waited is None else f", {waited}"))
    if facts.overdue:
        details.append("overdue")
    if facts.carried_over:
        details.append("carried over")
    if facts.source_gone:
        details.append("source no longer in local mail")
    details += [text for text in (facts.activity, facts.replied) if text is not None]
    if proposals := len(facts.proposals):
        details.append(f"{proposals} {'proposal' if proposals == 1 else 'proposals'}")
    return action.title + (" — " + " · ".join(details) if details else "")


@dataclass(frozen=True)
class ActionRow:
    """What an action's row paints: its title, a meta line, chips, and whether it is muted
    (completed)."""

    title: str
    meta: str
    chips: tuple[Chip, ...]
    muted: bool
    avatar: str = ""


def action_row(action: Action, *, today: date, zone: ZoneInfo, now: datetime) -> ActionRow:
    """The painted row for ``action``, from the same details as ``describe``."""
    return row_from_details(action, action_details(action, today=today, zone=zone, now=now))


def row_from_details(action: Action, facts: ActionDetails) -> ActionRow:
    """``action_row``, from details already worked out."""
    # Who it is with (B08): a waiting row starts with the person and how long it has waited,
    # "Alex · 3 days", or without a name "Waiting 3 days".
    if not facts.waiting:
        lead: tuple[str | None, ...] = (person_text(action),)
    elif action.person is None:
        lead = (waited_text(facts),)
    else:
        lead = (action.person, waited_for(facts))
    meta = [
        text
        for text in (
            *lead,
            completed_text(facts),
            target_text(facts, reason=False),  # The detail pane gives the reason.
            None if facts.due is None else f"Due {facts.due}",
            priority_text(action.priority),
            f"{facts.steps_done}/{facts.steps} steps" if facts.steps else None,
            repeat_short(action),
        )
        if text is not None
    ]
    if action.project is not None:
        meta.append(action.project.name)
    if (tags := tags_text(action.tags)) is not None:
        meta.append(tags)
    chips: list[Chip] = []
    if facts.overdue:
        chips.append(Chip("Overdue", ChipTone.WARNING))
    if facts.new_messages:  # Any new message is unseen activity; an owner's reply alone isn't new.
        chips.append(Chip(f"{facts.new_messages} new in thread", ChipTone.ACCENT))
    proposal = proposal_chip(facts.proposals)
    if proposal is not None:
        chips.append(proposal)
    return ActionRow(
        title=action.title,
        meta=" · ".join(meta) if meta else NO_DATES,
        chips=tuple(chips),
        muted=facts.completed is not None,
        avatar=_avatar(action) if facts.waiting else "",
    )


def _avatar(action: Action) -> str:
    """A waiting row's avatar: the initials of whom it waits on, else the first letters of
    its email's sender, else "?"."""
    if action.person is not None:
        return initials(action.person)
    return action.sources[0].sender_address[:2].upper() if action.sources else "?"


def has_activity(action: Action) -> bool:
    """Whether the action's threads have anything the owner hasn't marked seen."""
    return action.thread is not None and action.thread.unseen


def can_reply(action: Action) -> bool:
    """Whether the action's first email still in local mail can be answered from Gmail.

    The draft service replies to that same email.
    """
    source = next((source for source in action.sources if source.available), None)
    link = None if source is None else source.web_link
    return link is not None and link.scheme == "https" and link.host == "mail.google.com"


class ActionRowDelegate(QStyledItemDelegate):
    """Paints an ``ActionRow`` with the brief list's helpers, ``drawText`` only."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: _Index) -> None:
        row = index.data(ROW_ROLE)
        if not isinstance(row, ActionRow):
            super().paint(painter, option, index)
            return
        tokens = current_tokens()
        rect: QRect = option.rect
        state: QStyle.StateFlag = option.state
        painter.save()
        painter.setClipRect(rect)  # Chips that don't fit stop at the row's edge.
        paint_selection(painter, rect, state, tokens)
        width = max(0, rect.width() - 78)
        left = rect.left() + 50
        painter.setPen(hairline_pen(tokens.border_strong))
        painter.setBrush(QColor(tokens.nav_selection) if row.muted else Qt.BrushStyle.NoBrush)
        if row.avatar:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tokens.nav_selection))
            painter.drawEllipse(QRectF(rect.left() + 12, rect.top() + 14, 32, 32))
            painter.setPen(QColor(tokens.text_secondary))
            painter.setFont(ui_font(9, medium=True))
            painter.drawText(
                QRect(rect.left() + 12, rect.top() + 14, 32, 32),
                int(Qt.AlignmentFlag.AlignCenter),
                row.avatar,
            )
            left = rect.left() + 56
        else:
            if not row.muted and state & QStyle.StateFlag.State_Selected:
                painter.setPen(hairline_pen(tokens.accent_fg))
                painter.setBrush(QColor(tokens.accent_fg))
            painter.drawEllipse(QRectF(rect.left() + 18, rect.top() + 14, 18, 18))
        if row.muted:
            painter.setPen(QColor(tokens.text_secondary))
            painter.drawText(
                QRect(rect.left() + 18, rect.top() + 14, 18, 18),
                int(Qt.AlignmentFlag.AlignCenter),
                "✓",
            )
        top = paint_lines(
            painter,
            left,
            rect.top() + ROW_PAD_V,
            width,
            row.title,
            elided(row.meta, ui_metrics(META_PX), width),
            title_color=tokens.text_secondary if row.muted else tokens.text,
            subtitle_color=tokens.text_muted if row.muted else tokens.text_secondary,
        )
        if row.chips:
            paint_chips(painter, row.chips, left, top + CHIP_GAP)
        painter.setFont(ui_font(15))
        painter.setPen(QColor(tokens.text_muted))
        painter.drawText(
            QRect(rect.right() - 23, rect.top(), 15, rect.height()),
            int(Qt.AlignmentFlag.AlignVCenter),
            "›",
        )
        paint_focus_ring(painter, rect, state, tokens.accent_fg)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: _Index) -> QSize:
        row = index.data(ROW_ROLE)
        if not isinstance(row, ActionRow):
            return super().sizeHint(option, index)
        # No width of its own: a row takes the viewport's width, so it never widens the page.
        return QSize(0, row_height(bool(row.chips)))


class ActionList(ActivatingList):
    """One view's actions as painted rows. With ``set_page_scroll``, Page Up and Page Down
    scroll the selected action's detail while the whole list fits."""

    def __init__(self, view: ActionFilter) -> None:
        super().__init__()
        self.setObjectName("actionList")
        self.setAccessibleName(f"{_TAB_NAMES[view]} actions")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setUniformItemSizes(False)
        self.setItemDelegate(ActionRowDelegate(self))
        self._page_scroll: QScrollBar | None = None

    def set_page_scroll(self, bar: QScrollBar | None) -> None:
        self._page_scroll = bar

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if page_detail(self, self._page_scroll, event):
            return
        super().keyPressEvent(event)


class ActionsPanel(QWidget):
    """Lists actions per view beside the selected one's detail, and asks the window to act;
    it changes nothing itself.

    ``action_requested(kind, action)`` carries EDIT, COMPLETE, REOPEN, DELETE, SEEN, SKIP or
    PROPOSALS and the selected Action, and ``draft_requested(kind, action)`` a DraftKind and
    the Action. ``step_toggled(action, step_id, done)`` and ``step_added(action, text)`` ask
    to tick or untick a step of the selected action, or add one (B04). Opening a source
    needs no backend, so the panel does it directly.
    """

    organize_requested = Signal()
    group_changed = Signal()
    new_task_requested = Signal()
    action_requested = Signal(str, object)
    draft_requested = Signal(object, object)
    notes_requested = Signal(object)
    step_toggled = Signal(object, object, bool)
    step_added = Signal(object, str)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("actionsPanel")
        self._actions: dict[ActionFilter, tuple[Action, ...]] = dict.fromkeys(ActionFilter, ())
        self._totals: dict[ActionFilter, int | None] = dict.fromkeys(ActionFilter)
        # The day, zone and moment the lists were last shown for; the detail uses them too.
        self._moment: tuple[date, ZoneInfo, datetime] | None = None
        self._filling = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.splitter = HairlineSplitter(Qt.Orientation.Horizontal)
        list_side = QWidget()
        list_side.setObjectName("actionsListPane")
        list_side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        side = QVBoxLayout(list_side)
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(0)
        heading = plain_label("Your actions", px=TITLE_PX, semibold=True)
        heading.setObjectName("actionsHeading")
        heading.setContentsMargins(12, 10, 12, 4)
        heading.hide()
        heading_row = QHBoxLayout()
        heading_row.addWidget(heading, 1)
        self.new_task_button = outline_button(
            "&New task", "newTaskButton", mnemonic=True, primary=True, icon_name="plus"
        )
        self.new_task_button.setAccessibleName("New task")
        self.new_task_button.setToolTip("Create a task (Ctrl+N)")
        self.new_task_button.clicked.connect(self.new_task_requested.emit)
        heading_row.addWidget(self.new_task_button)
        heading_row.setContentsMargins(0, 0, ROW_PAD_H, 0)
        side.addLayout(heading_row)
        grouping = QHBoxLayout()
        grouping.setContentsMargins(14, 10, 14, 10)
        self.group = QComboBox()
        self.group.setObjectName("actionGroup")
        # Keep the project filter in the Tab order on Cocoa as well as Windows.
        self.group.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.group.setAccessibleName("Filter tasks by project, life area, tag or person")
        # Seven characters: with the gap beside it, the page is no wider than before.
        self.group.setMinimumContentsLength(7)
        self.group.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.group.addItem("All projects", "all")
        self.group.setFont(ui_font(9))
        self.group.currentIndexChanged.connect(lambda _index: self.group_changed.emit())
        grouping.addWidget(self.group, 1)
        self.organize_button = outline_button("More", "organizeButton", compact=True)
        self.organize_button.setAccessibleName("Manage projects and life areas")
        tools = QMenu(self.organize_button)
        tools.addAction("Projects & areas", self.organize_requested.emit)
        search_action = tools.addAction("Search actions")
        search_action.triggered.connect(self._show_search)
        self.organize_button.setMenu(tools)
        grouping.addWidget(self.organize_button)
        self.group_toolbar = QWidget()
        self.group_toolbar.setObjectName("actionsToolbar")
        self.group_toolbar.setFixedHeight(52)
        self.group_toolbar.setLayout(grouping)
        side.addWidget(self.group_toolbar)
        self.search = QLineEdit()
        self.search.setObjectName("actionSearch")
        self.search.setAccessibleName("Search actions in the current view")
        self.search.setPlaceholderText("Search actions")
        self.search.textChanged.connect(self._filter)
        self.search_toolbar = QWidget()
        self.search_toolbar.setObjectName("waitingToolbar")
        self.search_toolbar.setFixedHeight(52)
        search_row = QHBoxLayout(self.search_toolbar)
        search_row.setContentsMargins(14, 9, 14, 9)
        search_row.addWidget(self.search, 1)
        self.waiting_count = plain_label("", tone="muted", px=9)
        self.waiting_count.setObjectName("waitingCount")
        search_row.addWidget(self.waiting_count)
        self.search_toolbar.hide()
        side.addWidget(self.search_toolbar)
        self.tabs = QTabBar()
        self.tabs.setObjectName("actionsTabs")
        self.tabs.setFont(ui_font(9))
        self.tabs.setAccessibleName("Action views")
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        self.tabs.setMinimumWidth(135)
        self.tabs.setElideMode(Qt.TextElideMode.ElideRight)
        # Tab reaches it on every platform, not only with macOS's keyboard navigation on.
        self.tabs.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        grouping.insertWidget(0, self.tabs)
        grouping.removeWidget(self.organize_button)
        grouping.addWidget(self.organize_button)
        self.organize_button.setProperty("variant", "ghost")
        self.group.setMinimumContentsLength(8)
        self.group.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.stack = QStackedWidget()
        self.stack.setObjectName("actionsStack")
        self.lists: dict[ActionFilter, QListWidget] = {}
        self.detail = ActionDetailPane()
        self.detail.setMinimumWidth(400)
        for view in ActionFilter:
            listing = ActionList(view)
            listing.set_page_scroll(self.detail.verticalScrollBar())
            listing.currentRowChanged.connect(lambda _row, shown=view: self._row_changed(shown))
            listing.itemActivated.connect(lambda _item: self._request(EDIT))
            self.lists[view] = listing
            self.tabs.addTab(_TAB_NAMES[view])
            self.stack.addWidget(listing)
        self.tabs.setTabVisible(list(ActionFilter).index(ActionFilter.WAITING), False)
        self.tabs.currentChanged.connect(self._view_changed)
        side.addWidget(self.stack, 1)
        list_side.setMinimumWidth(220)
        self.splitter.addWidget(list_side)
        self.detail_host = QStackedWidget()
        self.detail_host.setObjectName("actionDetailHost")
        self.detail_host.setAccessibleName("Action details and editor")
        self.detail_host.addWidget(self.detail)
        self.splitter.addWidget(self.detail_host)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes([350, 525])
        layout.addWidget(self.splitter)
        detail = self.detail
        self.edit_button = detail.edit_button
        self.complete_button = detail.complete_button
        self.delete_button = detail.delete_button
        self.skip_button = detail.skip_button
        self.source_button = detail.source_button
        self.seen_button = detail.seen_button
        self.proposals_button = detail.proposals_button
        self.evidence_button = detail.evidence_button
        self.schedule_button = detail.schedule_button
        self.breakdown_button = detail.breakdown_button
        self.draft_button = detail.draft_button
        self.draft_menu = QMenu(self.draft_button)
        self.reply_draft = self.draft_menu.addAction("Reply to its email")
        self.reply_draft.triggered.connect(lambda: self._request_draft(DraftKind.REPLY))
        for kind, name in (
            (DraftKind.EMAIL, "Email"),
            (DraftKind.NOTE, "Note"),
            (DraftKind.MESSAGE, "Message"),
        ):
            menu_action = self.draft_menu.addAction(name)
            menu_action.triggered.connect(
                lambda _checked=False, chosen=kind: self._request_draft(chosen)
            )
        self.draft_button.setMenu(self.draft_menu)
        self.linked_notes = self.draft_menu.addAction("Open linked notes")
        self.linked_notes.triggered.connect(lambda: self.notes_requested.emit(self.selected()))
        self.edit_button.clicked.connect(lambda: self._request(EDIT))
        self.complete_button.clicked.connect(self._complete_or_reopen)
        self.delete_button.clicked.connect(lambda: self._request(DELETE))
        self.skip_button.clicked.connect(self._skip)
        self.seen_button.clicked.connect(self._mark_seen)
        self.proposals_button.clicked.connect(self._show_proposals)
        self.evidence_button.clicked.connect(lambda: self._request(EVIDENCE))
        self.schedule_button.clicked.connect(self._schedule)
        self.breakdown_button.clicked.connect(self._break_down)
        self.source_button.clicked.connect(self._open_source)
        detail.step_toggled.connect(self._toggle_step)
        detail.step_added.connect(self._add_step)
        # Tab: the views, the list shown, then the detail's controls in display order.
        chain: list[QWidget] = [
            self.new_task_button,
            self.group,
            self.organize_button,
            self.search,
            self.tabs,
            *self.lists.values(),
            *detail.focus_order(),
        ]
        for first, second in itertools.pairwise(chain):
            QWidget.setTabOrder(first, second)
        self._busy = False
        self._refresh()

    def grouping(self) -> tuple[str, str | None]:
        value = self.group.currentData()
        if isinstance(value, str):
            kind, _, public_id = value.partition(":")
            return kind, public_id or None
        return "all", None

    def _show_search(self) -> None:
        self.search_toolbar.show()
        self.search.setFocus()

    def show_groups(
        self,
        projects: tuple[Project, ...],
        areas: tuple[LifeArea, ...],
        tags: tuple[str, ...] = (),
        people: tuple[str, ...] = (),
    ) -> None:
        selected = self.group.currentData()
        self.group.blockSignals(True)
        self.group.clear()
        self.group.addItem("All projects", "all")
        self.group.addItem("Unassigned", "unassigned")
        for area in areas:
            self.group.addItem(f"Area: {area.name}", "area:" + area.public_id)
        for project in projects:
            suffix = " (archived)" if project.archived_at_utc else ""
            self.group.addItem(f"Project: {project.name}{suffix}", "project:" + project.public_id)
        for tag in tags:
            self.group.addItem(f"Tag: {tag}", "tag:" + tag_key(tag))
        for person in people:  # Who tasks wait on or are for (B08), matched as tags are.
            self.group.addItem(f"Person: {person}", "person:" + person_key(person))
        self.group.setCurrentIndex(max(0, self.group.findData(selected)))
        self.group.blockSignals(False)

    def clear_group(self) -> None:
        self.group.blockSignals(True)
        self.group.setCurrentIndex(0)
        self.group.blockSignals(False)

    def view(self) -> ActionFilter:
        return list(ActionFilter)[self.tabs.currentIndex()]

    def show_view(self, view: ActionFilter) -> None:
        index = list(ActionFilter).index(view)
        self.tabs.setCurrentIndex(index)
        self.stack.setCurrentIndex(index)

    def select_action(self, public_id: str) -> None:
        """Select a newly created task once, without rebuilding the other rows' details."""
        view = self.view()
        for index, action in enumerate(self._actions[view]):
            if action.public_id == public_id:
                self.lists[view].setCurrentRow(index)
                return

    def selected(self) -> Action | None:
        view = self.view()
        row = self.lists[view].currentRow()
        actions = self._actions[view]
        return actions[row] if 0 <= row < len(actions) else None

    def reveal_action(self, action: Action, view: ActionFilter) -> None:
        """Reveal a canonical task even when it falls beyond a bounded completed list."""
        self.show_view(view)
        self.search.clear()
        actions = self._actions[view]
        if self._moment is not None and not any(
            item.public_id == action.public_id for item in actions
        ):
            today, zone, now = self._moment
            self.show_actions(
                view,
                (action, *actions),
                today=today,
                zone=zone,
                now=now,
                total=self._totals[view],
            )
        self.select_action(action.public_id)

    def show_actions(
        self,
        view: ActionFilter,
        actions: tuple[Action, ...],
        *,
        today: date,
        zone: ZoneInfo,
        now: datetime,
        total: int | None = None,
    ) -> None:
        """Replace one view's list, keeping the selection on the same action when it remains.

        ``total`` is how many the view holds when the list shows only some, so the tab can
        say "Completed (200+)".
        """
        listing = self.lists[view]
        previous = self._actions[view]
        row = listing.currentRow()
        kept = previous[row].public_id if 0 <= row < len(previous) else None
        self._actions[view] = actions
        self._totals[view] = total
        if view is ActionFilter.WAITING:
            self.waiting_count.setText(f"{len(actions)} active")
        self._moment = (today, zone, now)
        self._filling = True
        try:
            clear_list(listing)
            for action in actions:
                facts = action_details(action, today=today, zone=zone, now=now)
                item = QListWidgetItem(describe_details(action, facts))
                item.setData(ROW_ROLE, row_from_details(action, facts))
                listing.addItem(item)
            ids = [action.public_id for action in actions]
            if kept in ids:
                listing.setCurrentRow(ids.index(kept))
            elif actions:
                listing.setCurrentRow(min(max(row, 0), len(actions) - 1))
        finally:
            self._filling = False
        more = "+" if total is not None and total > len(actions) else ""
        self.tabs.setTabText(
            list(ActionFilter).index(view), f"{_TAB_NAMES[view]} ({len(actions)}{more})"
        )
        if view is self.view():
            self._filter(self.search.text())
            self._refresh()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.new_task_button.setEnabled(not busy)
        self.organize_button.setEnabled(not busy)
        self.group.setEnabled(not busy)
        self._update_buttons()

    def _view_changed(self, index: int) -> None:
        self.tabs.setVisible(self.view() is not ActionFilter.WAITING)
        self.group_toolbar.setVisible(self.view() is not ActionFilter.WAITING)
        self.search_toolbar.setVisible(self.view() is ActionFilter.WAITING)
        if self.search_toolbar.isHidden():
            self.search.clear()  # A search nobody can see or clear must not hide actions.
        self.waiting_count.setVisible(self.view() is ActionFilter.WAITING)
        self.stack.setCurrentIndex(index)
        self.search.setPlaceholderText(
            "Search waiting items" if self.view() is ActionFilter.WAITING else "Search actions"
        )
        self._filter(self.search.text())
        self._refresh()

    def _filter(self, text: str) -> None:
        listing = self.lists[self.view()]
        query = text.casefold().strip()
        first: int | None = None
        for row in range(listing.count()):
            item = listing.item(row)
            if item is not None:
                visible = query in item.text().casefold()
                item.setHidden(not visible)
                if visible and first is None:
                    first = row
        selected = listing.currentItem()
        if selected is None or selected.isHidden():
            listing.setCurrentRow(-1 if first is None else first)

    def _row_changed(self, view: ActionFilter) -> None:
        if not self._filling and view is self.view():
            self._refresh()

    def _refresh(self) -> None:
        """Show the selected action in the detail, or the view's empty state."""
        action = self.selected()
        if action is None or self._moment is None:
            self.detail.show_empty(self.view())
        else:
            today, zone, now = self._moment
            self.detail.show_action(action, today=today, zone=zone, now=now)
        self._update_buttons()

    def _update_buttons(self) -> None:
        action = self.selected()
        completed = self.view() is ActionFilter.COMPLETED
        waiting = self.view() is ActionFilter.WAITING
        self.complete_button.setText(
            "Re&open" if completed else "Mark received" if waiting else "Com&plete"
        )
        self.draft_button.setText("Draft follow-up" if waiting else "Dra&ft reply")
        for button, primary in ((self.complete_button, not waiting), (self.draft_button, waiting)):
            set_variant(button, "primary" if primary else "outline")
        enabled = action is not None and not self._busy
        for button in (self.edit_button, self.complete_button, self.delete_button):
            button.setEnabled(enabled)
        self.detail.set_can_skip(not completed and action is not None and can_skip(action))
        self.skip_button.setEnabled(enabled)
        self.source_button.setEnabled(action is not None and gmail_source(action) is not None)
        self.evidence_button.setEnabled(enabled and action is not None and bool(action.sources))
        self.seen_button.setEnabled(enabled and action is not None and has_activity(action))
        self.proposals_button.setEnabled(
            enabled and action is not None and bool(pending_proposals(action))
        )
        self.draft_button.setEnabled(enabled)
        self.schedule_button.setEnabled(
            enabled and action is not None and action.status is ActionStatus.OPEN
        )
        self.breakdown_button.setEnabled(
            enabled and action is not None and self.detail.breakdown_blocked is None
        )
        self.reply_draft.setEnabled(action is not None and can_reply(action))
        self.detail.arrange_controls()

    def set_breakdown_access(self, *, ai_ready: bool, local_mail: bool) -> None:
        """Whether AI breakdown can be offered at all (ADR 0033); the task shown follows."""
        self.detail.set_breakdown_access(ai_ready=ai_ready, local_mail=local_mail)
        self._refresh()

    def _request(self, kind: str) -> None:
        action = self.selected()
        if action is not None and not self._busy:
            self.action_requested.emit(kind, action)

    # Forwarded even while busy: the window says so, and puts back a tick it can't save.
    def _toggle_step(self, step_id: int, done: bool) -> None:
        action = self.selected()
        if action is not None:
            self.step_toggled.emit(action, step_id, done)

    def _add_step(self, text: str) -> None:
        action = self.selected()
        if action is not None:
            self.step_added.emit(action, text)

    def _request_draft(self, kind: DraftKind) -> None:
        action = self.selected()
        if action is None or self._busy or (kind is DraftKind.REPLY and not can_reply(action)):
            return
        self.draft_requested.emit(kind, action)

    def _complete_or_reopen(self) -> None:
        self._request(REOPEN if self.view() is ActionFilter.COMPLETED else COMPLETE)

    def _skip(self) -> None:
        action = self.selected()
        if action is not None and can_skip(action):
            self._request(SKIP)

    def _mark_seen(self) -> None:
        action = self.selected()
        if action is not None and has_activity(action):
            self._request(SEEN)

    def _schedule(self) -> None:
        action = self.selected()
        if action is not None and action.status is ActionStatus.OPEN:
            self._request(SCHEDULE)

    def _break_down(self) -> None:
        if self.selected() is not None and self.detail.breakdown_blocked is None:
            self._request(BREAKDOWN)

    def _show_proposals(self) -> None:
        action = self.selected()
        if action is not None and pending_proposals(action):
            self._request(PROPOSALS)

    def action_with_id(self, public_id: str) -> Action | None:
        """The action with this ID in any view, as last shown."""
        for actions in self._actions.values():
            for action in actions:
                if action.public_id == public_id:
                    return action
        return None

    def _open_source(self) -> None:
        action = self.selected()
        link = None if action is None else gmail_source(action)
        if link is not None:
            QDesktopServices.openUrl(QUrl(link))
