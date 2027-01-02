"""Desktop transitions, cancellation, local restoration and safe rendering."""

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from pytestqt.qtbot import QtBot

from mailbrief.domain.actions import (
    Action,
    ActionEdit,
    ActionFilter,
    ActionProposal,
    ActionRepeat,
    ActionStep,
    DeadlineChange,
    StepEdit,
    SuggestionState,
    TaskChoice,
    ThreadLink,
    person_key,
    tag_key,
)
from mailbrief.domain.analysis import DeadlinePrecision
from mailbrief.domain.availability import UnscheduledTasks
from mailbrief.domain.breakdown import (
    BreakdownApplied,
    BreakdownEnding,
    BreakdownOptions,
    BreakdownOutcome,
    BreakdownPreview,
    BreakdownProposal,
    BreakdownRequest,
    BreakdownStatus,
    KeptStep,
)
from mailbrief.domain.briefs import (
    AutoSendStatus,
    BriefRunResult,
    BriefStatus,
    TransmissionPreview,
)
from mailbrief.domain.cached_mail import CachedAccount, CachedMailPage, InboxPage
from mailbrief.domain.calendar_planning import (
    CalendarPlan,
    CalendarPlanningRequest,
    PlanningOptions,
    PlanningOutcome,
    PlanningPreview,
    PlanningStatus,
)
from mailbrief.domain.capture import CaptureRequest
from mailbrief.domain.common import utc_now
from mailbrief.domain.day_plans import DayPlan, DayPlanItem, PlanTransfer
from mailbrief.domain.digests import (
    DailyDigest,
    DigestStatus,
    SavedBriefSummary,
    SyncProgress,
    SyncResult,
    SyncStatus,
)
from mailbrief.domain.drafting import PreviewLine
from mailbrief.domain.drafts import Draft, DraftKind
from mailbrief.domain.events import (
    ActionMarker,
    AppliedBatch,
    AppliedChange,
    CalendarEvent,
    CalendarRange,
    ChangeKind,
    EventChange,
    EventEdit,
    FocusDay,
    FocusTask,
    ScheduledBlock,
)
from mailbrief.domain.evidence import TaskEvidence
from mailbrief.domain.google_calendar import CalendarSyncResult, GoogleCoverage, GoogleEvent
from mailbrief.domain.messages import RankedMessage
from mailbrief.domain.preferences import OwnerPreferences, PreferencesEdit
from mailbrief.domain.projects import AreaEdit, LifeArea, Project, ProjectEdit
from mailbrief.domain.recurrence import RepeatEdit, RepeatRule
from mailbrief.domain.search import SearchHit, SearchResults
from mailbrief.domain.today import DaySummary
from mailbrief.domain.weekly_review import WeeklyReview, WeeklyReviewRecord
from mailbrief.domain.work_blocks import BlockSaved, BlockTime, WorkBlock
from mailbrief.domain.working_hours import HoursEdit, WorkingHours
from mailbrief.errors import ConfigurationError
from mailbrief.ports.calendar import CalendarNotAllowedError
from mailbrief.ports.errors import AuthenticationRequiredError, ProviderError
from mailbrief.services.actions import AcceptedInto, DecisionSnapshot
from mailbrief.services.breakdown import BreakdownGate, BreakdownPlan
from mailbrief.services.brief import ConsentGate, ShortlistGate
from mailbrief.services.calendar_planning import PlanningGate, PreparedPlan
from mailbrief.services.consent import NO_CONSENT
from mailbrief.services.events import EventConflictError, EventNotFoundError
from mailbrief.services.evidence import local_evidence
from mailbrief.services.google_calendar import sync_window
from mailbrief.services.local_setup import SetupProgress, SetupState, SetupStatus
from mailbrief.services.preferences import PreferencesConflictError
from mailbrief.services.today import needs_attention, new_replies
from mailbrief.services.upcoming import overview
from mailbrief.services.weekly_review import WeeklyReviewConflictError, still_open
from mailbrief.ui.insights_backend import InsightsBackend
from mailbrief.ui.main_window import MainWindow
from mailbrief.ui.preferences import DesktopPreferences
from tests.factories import make_action, make_digest_item, make_message
from tests.ui.brief_view import detail, shown_text
from tests.ui.fake_drafts import FakeDrafts


class FakeBackend(FakeDrafts):
    async def insights(self) -> "InsightsBackend":
        raise RuntimeError("Insights is not configured in this fixture.")

    async def local_ai_status(self) -> SetupStatus:
        return SetupStatus(SetupState.NOT_SET_UP)

    async def setup_local_ai(self, progress: Callable[[SetupProgress], None]) -> SetupStatus:
        return SetupStatus(SetupState.READY)

    async def remove_local_ai(self) -> None:
        pass

    async def sync_inbox(
        self, cancel: asyncio.Event, progress: Callable[[SyncProgress], None]
    ) -> SyncResult:
        return SyncResult(
            account_id="me@example.com",
            range_start_utc=datetime(2026, 9, 1, tzinfo=UTC),
            range_end_utc=datetime(2026, 10, 1, tzinfo=UTC),
            status=SyncStatus.COMPLETE,
            page_count=1,
            message_count=0,
        )

    async def inbox_messages(
        self, account_email: str, offset: int = 0, *, query: str = "", cached_page: bool = False
    ) -> InboxPage:
        return InboxPage(account_email=account_email, offset=offset, query=query)

    async def browse_inbox(
        self,
        account_email: str,
        cancel: asyncio.Event,
        *,
        load_more: bool = False,
        query: str = "",
    ) -> InboxPage:
        return await self.inbox_messages(account_email, query=query)

    async def current_search_hit(self, hit: SearchHit) -> bool:
        return hit.provider_account_id is None or hit in self.search_results.hits

    async def search(
        self, text: str, account_email: str | None, *, related: bool = False
    ) -> SearchResults:
        self.related_search = related
        self.searches.append((text, account_email))
        if self.search_fail is not None:
            raise self.search_fail
        return self.search_results

    async def inbox_position(self, account_email: str, provider_message_id: str) -> int | None:
        return self.inbox_positions.get(provider_message_id)

    async def set_wanted(self, account_email: str, provider_message_id: str, wanted: bool) -> None:
        self.wanted_marks.append((account_email, provider_message_id, wanted))

    def __init__(self) -> None:
        super().__init__()
        self.searches: list[tuple[str, str | None]] = []
        self.search_results = SearchResults()
        self.search_fail: Exception | None = None
        self.inbox_positions: dict[str, int] = {}
        self.wanted_marks: list[tuple[str, str, bool]] = []
        self.saved = DailyDigest(
            account_id="owner@example.com",
            local_date=date(2026, 9, 4),
            timezone_name="UTC",
            generated_at_utc=datetime(2026, 9, 4, 12, tzinfo=UTC),
            status=DigestStatus.COMPLETE,
            items=(
                make_digest_item(
                    subject='<a href="https://evil.example">private subject</a>',
                    source_url="https://mail.google.com/mail/u/?authuser=owner%40example.com#all/abc",
                ),
            ),
        )
        self.calls = 0
        self.loads = 0
        self.action_calls: list[tuple[object, ...]] = []
        self.repeats: list[RepeatRule | RepeatEdit | None] = []  # Each create's or save's.
        self.deadlines: list[DeadlineChange | None] = []  # Each create's or save's.
        self.closed_repeat: ActionRepeat | None = None  # What a complete or skip returns.
        self.action_fail: Exception | None = None
        self.list_calls = 0
        self.list_fail: Exception | None = None
        self.projects: tuple[Project, ...] = ()
        self.tags: tuple[str, ...] = ()
        self.areas: tuple[LifeArea, ...] = ()
        self.actions: dict[ActionFilter, tuple[Action, ...]] = {}
        self.day_calls: list[date] = []
        self.day_fail: Exception | None = None
        self.action_counts: dict[ActionFilter, int] = {}
        self.count_calls: list[ActionFilter] = []
        self.candidates: tuple[str, ...] = ("message-1",)
        self.blocked: frozenset[str] = frozenset()
        self.outside: frozenset[str] = frozenset()
        self.declined: frozenset[str] = frozenset()
        self.limit = 10
        self.closed = False
        self.cleaned = False
        self.fail: Exception | None = None
        self.connect_fail: Exception | None = None
        self.started = asyncio.Event()
        self.selected: tuple[str, ...] | None = None
        self.approved = False
        self.preferences = DesktopPreferences()
        # The owner's preferences, as the database would hold them.
        self.owner_preferences = OwnerPreferences.defaults()
        self.focus_plans: dict[date, DayPlan] = {}
        self.day_plan_calls: list[tuple[date, date]] = []  # Each read of a run of days.
        # The weekly review (P5-1): each week read, and the review records by week.
        self.review_calls: list[date] = []
        self.week_records: dict[date, WeeklyReviewRecord] = {}
        self.owner_fail: Exception | None = None
        self.owner_saves: list[tuple[PreferencesEdit, int]] = []
        # Saved briefs by account and day, the missed days offered, and each generate's day.
        self.briefs: dict[tuple[str, date], DailyDigest] = {}
        self.missed: tuple[date, ...] = ()
        self.generated_days: list[date | None] = []
        self.key_value: SecretStr | None = None
        self.revoked = False
        # The actions continuing each message's thread, for every brief shown; links_fail
        # makes every read fail. source_added and add_changed are what accept_into reports,
        # and undo_previous the decision the last undo was given to put back.
        self.links: dict[str, tuple[ThreadLink, ...]] = {}
        self.links_fail: Exception | None = None
        self.link_calls: list[DailyDigest] = []
        # The pending proposals of each message's email, for every brief shown;
        # proposals_fail makes every read fail.
        self.proposals: dict[str, tuple[ActionProposal, ...]] = {}
        self.proposals_fail: Exception | None = None
        self.proposal_calls: list[DailyDigest] = []
        self.proposals_created = 0  # What a brief run reports having proposed.
        self.events: dict[str, CalendarEvent] = {}
        self.deleted_events: set[str] = set()
        # Work blocks (ADR 0028): each block with its task, and the unscheduled ones.
        self.blocks: dict[str, ScheduledBlock] = {}
        self.unscheduled_blocks: set[str] = set()
        self.block_calls: list[tuple[object, ...]] = []
        self.block_fail: Exception | None = None
        self.open_task_list: tuple[TaskChoice, ...] = ()
        # Working hours and the tasks to schedule (ADR 0029).
        self.hours = WorkingHours.unset()
        self.hours_calls: list[tuple[object, ...]] = []
        self.hours_fail: Exception | None = None
        self.unscheduled = UnscheduledTasks()
        self.free_at: datetime | None = None
        self.markers: list[ActionMarker] = []
        self.event_calls: list[tuple[object, ...]] = []
        self.event_fail: Exception | None = None
        # Google Calendar (ADR 0018, phase 2): the saved account, the cache a sync fills,
        # and each call. calendar_fail makes every calendar call raise.
        self.calendar_permission: bool | None = None  # What calendar_allowed answers.
        self.calendar_grants = True  # What Allow Google Calendar gets from Google.
        self.calendar_fail: Exception | None = None
        self.calendar_calls: list[tuple[object, ...]] = []
        self.google_events: list[GoogleEvent] = []
        self.google_coverage: GoogleCoverage | None = None
        self.calendar_result = CalendarSyncResult(calendars=1, synced=1, failed=0, events=0)
        self.calendar_now = datetime(2026, 9, 4, 12, tzinfo=UTC)
        # Plan with AI (ADR 0018, phase 3b): each call, what preparing and asking answer,
        # and what applying fails with.
        self.planning_calls: list[tuple[object, ...]] = []
        self.planning_first_use = True
        self.planning_outcome = PlanningOutcome(
            status=PlanningStatus.PROPOSED, plan=CalendarPlan(proposals=())
        )
        self.planning_fail: Exception | None = None
        self.planning_hold: asyncio.Event | None = None  # Asking waits on it when set.
        self.apply_fail: Exception | None = None
        self.undone: list[AppliedBatch] = []
        # Break down with AI (ADR 0033): each call, what preparing and asking answer, and
        # what applying fails with.
        self.breakdown_calls: list[tuple[object, ...]] = []
        self.breakdown_first_use = True
        self.breakdown_steps: tuple[str, ...] = ("Book the room", "Send the invitations")
        self.breakdown_missing: tuple[str, ...] = ()
        self.breakdown_status = BreakdownStatus.PROPOSED
        self.breakdown_error: str | None = None
        self.breakdown_fail: Exception | None = None
        self.breakdown_hold: asyncio.Event | None = None  # Asking waits on it when set.
        self.breakdown_apply_fail: Exception | None = None
        self.owner_uses: tuple[str, ...] = ()
        # Automatic runs: what each returns (or raises), how many ran, and an optional hold.
        self.automatic_calls = 0
        self.window: MainWindow | None = None  # Set by a test that watches the window's panels.
        self.automatic_result: BriefRunResult | Exception | None = None
        self.automatic_hold: asyncio.Event | None = None
        self.automatic_panels: list[tuple[bool, bool]] = []
        # The automatic-analysis permission: None is "no consent yet".
        self.permission: AutoSendStatus | None = None
        self.permission_fail: Exception | None = None
        self.permission_saves: list[int] = []
        self.permission_accounts: list[str | None] = []
        self.source_added = True
        self.add_changed = True
        self.undo_previous: DecisionSnapshot | None = None
        self.sync = SyncResult(
            account_id="owner@example.com",
            range_start_utc=datetime(2026, 9, 4, tzinfo=UTC),
            range_end_utc=datetime(2026, 9, 5, tzinfo=UTC),
            status=SyncStatus.COMPLETE,
            page_count=1,
            message_count=1,
        )

    def reset_inbox_browsing(self) -> None:
        pass

    async def load_saved(self) -> DailyDigest:
        self.loads += 1
        return self.saved

    # Action calls record what the window asked for; action_fail makes the next one raise.
    async def _act(self, name: str, *args: object) -> None:
        self.action_calls.append((name, *args))
        if self.action_fail is not None:
            failure, self.action_fail = self.action_fail, None
            raise failure

    async def list_actions(self, view: ActionFilter) -> tuple[Action, ...]:
        self.list_calls += 1
        if self.list_fail is not None:
            raise self.list_fail
        return self.actions.get(view, ())

    async def task_evidence(self, public_id: str, account_email: str | None) -> TaskEvidence:
        return local_evidence(await self.get_action(public_id))

    async def get_action(self, public_id: str) -> Action:
        from mailbrief.services.actions import ActionNotFoundError

        for actions in self.actions.values():
            for action in actions:
                if action.public_id == public_id:
                    return action
        raise ActionNotFoundError("That action was not found.")

    async def capture(self, request: CaptureRequest) -> Action | Draft:
        if request.kind == "task":
            saved = await self.create_action(request.task_edit(), (), command_id=request.command_id)
            saved = saved.model_copy(update={"public_id": str(uuid4())})
            self.actions[ActionFilter.OPEN] = (*self.actions.get(ActionFilter.OPEN, ()), saved)
            return saved
        return self._add(DraftKind.NOTE, request.note_edit())

    async def capture_inbox(self) -> tuple[Action | Draft, ...]:
        records: tuple[Action | Draft, ...] = (
            *(task for group in self.actions.values() for task in group),
            *self.drafts.values(),
        )
        return tuple(
            record
            for record in records
            if record.capture_origin == "quick_capture" and record.capture_processed_at_utc is None
        )

    async def keep_capture(self, record: Action | Draft) -> Action | Draft:
        saved = record.model_copy(
            update={"capture_processed_at_utc": datetime.now(UTC), "revision": record.revision + 1}
        )
        if isinstance(saved, Draft):
            self.drafts[saved.public_id] = saved
        else:
            for view, group in self.actions.items():
                self.actions[view] = tuple(
                    saved if task.public_id == saved.public_id else task for task in group
                )
        return saved

    async def preview_plan_transfer(
        self, source: date, destination: date, move: bool
    ) -> PlanTransfer:
        before, after = (
            self.focus_plans.get(source, DayPlan(day=source)),
            self.focus_plans.get(destination, DayPlan(day=destination)),
        )
        return PlanTransfer(
            source=before,
            destination=after,
            move=move,
            task_ids=tuple(
                item.task_public_id
                for item in before.items
                if item.action is not None and item.action.status.value == "open"
            ),
        )

    async def apply_plan_transfer(self, preview: PlanTransfer, zone: ZoneInfo) -> DayPlan:
        result = preview.destination
        for key in preview.task_ids:
            result = await self.select_day_task(result.day, zone, key, result.revision)
        if preview.move:
            for item in preview.source.items:
                if item.task_public_id in preview.task_ids:
                    await self.deselect_day_task(
                        preview.source.day, item.public_id, preview.source.revision
                    )
        return result

    async def count_actions(self, view: ActionFilter) -> int:
        self.count_calls.append(view)
        return self.action_counts.get(view, len(self.actions.get(view, ())))

    async def accept_suggestion(self, suggestion_id: int) -> Action:
        await self._act("accept_suggestion", suggestion_id)
        return make_action(title="Approve the budget")

    async def brief_links(self, digest: DailyDigest) -> dict[str, tuple[ThreadLink, ...]]:
        self.link_calls.append(digest)
        if self.links_fail is not None:
            raise self.links_fail
        return self.links

    async def brief_proposals(self, digest: DailyDigest) -> dict[str, tuple[ActionProposal, ...]]:
        self.proposal_calls.append(digest)
        if self.proposals_fail is not None:
            raise self.proposals_fail
        return self.proposals

    async def apply_proposal(self, proposal_id: int, revision: int) -> Action:
        await self._act("apply_proposal", proposal_id, revision)
        return make_action(title="Send the deck", revision=revision + 1)

    async def undo_apply_proposal(self, proposal_id: int, revision: int) -> Action:
        await self._act("undo_apply_proposal", proposal_id, revision)
        return make_action(title="Send the deck", revision=revision + 1)

    async def dismiss_proposal(self, proposal_id: int) -> None:
        await self._act("dismiss_proposal", proposal_id)

    async def restore_proposal(self, proposal_id: int) -> None:
        await self._act("restore_proposal", proposal_id)

    async def accept_into(self, suggestion_id: int, public_id: str, revision: int) -> AcceptedInto:
        await self._act("accept_into", suggestion_id, public_id, revision)
        action = make_action(public_id=public_id, title="Send the deck", revision=revision + 1)
        return AcceptedInto(
            action,
            source_added=self.source_added,
            changed=self.add_changed,
            previous=DecisionSnapshot(
                SuggestionState.DISMISSED, None, datetime(2026, 9, 1, tzinfo=UTC)
            ),
        )

    async def undo_accept_into(
        self,
        suggestion_id: int,
        public_id: str,
        revision: int,
        remove_source: bool,
        *,
        previous: DecisionSnapshot,
    ) -> Action:
        self.undo_previous = previous
        await self._act("undo_accept_into", suggestion_id, public_id, revision, remove_source)
        return make_action(public_id=public_id, revision=revision + 1)

    async def mark_thread_seen(self, public_id: str, revision: int) -> Action:
        await self._act("mark_thread_seen", public_id, revision)
        return make_action(public_id=public_id, revision=revision + 1)

    async def dismiss_suggestion(self, suggestion_id: int) -> None:
        await self._act("dismiss_suggestion", suggestion_id)

    async def restore_suggestion(self, suggestion_id: int) -> None:
        await self._act("restore_suggestion", suggestion_id)

    async def unaccept_action(self, public_id: str, revision: int) -> None:
        await self._act("unaccept_action", public_id, revision)

    async def list_projects(self) -> tuple[Project, ...]:
        return self.projects

    async def list_areas(self) -> tuple[LifeArea, ...]:
        return self.areas

    async def list_organization(
        self,
    ) -> tuple[tuple[Project, ...], tuple[LifeArea, ...], tuple[str, ...], tuple[str, ...]]:
        listed = [action for actions in self.actions.values() for action in actions]
        people = tuple(sorted({action.person for action in listed if action.person}))
        return await self.list_projects(), await self.list_areas(), self.tags, people

    async def save_organization(
        self, kind: str, public_id: str | None, revision: int | None, edit: AreaEdit
    ) -> Project | LifeArea:
        await self._act("save_organization", kind, public_id, revision, edit)
        from uuid import uuid4

        values: dict[str, Any] = {
            "public_id": public_id or str(uuid4()),
            "revision": (revision or 0) + 1,
            "created_at_utc": datetime.now(UTC),
            "updated_at_utc": datetime.now(UTC),
        }
        if kind == "project" and isinstance(edit, ProjectEdit):
            result = Project(**edit.model_dump(), **values)
            self.projects = tuple(
                item for item in self.projects if item.public_id != result.public_id
            ) + (result,)
            return result
        area = LifeArea(**edit.model_dump(), **values)
        self.areas = tuple(item for item in self.areas if item.public_id != area.public_id) + (
            area,
        )
        return area

    async def archive_project(self, public_id: str, revision: int, archived: bool) -> Project:
        await self._act("archive_project", public_id, revision, archived)
        project = next(item for item in self.projects if item.public_id == public_id)
        result = project.model_copy(
            update={
                "revision": revision + 1,
                "archived_at_utc": datetime.now(UTC) if archived else None,
            }
        )
        self.projects = tuple(
            result if item.public_id == public_id else item for item in self.projects
        )
        return result

    async def delete_area(self, public_id: str, revision: int) -> None:
        await self._act("delete_area", public_id, revision)
        self.areas = tuple(item for item in self.areas if item.public_id != public_id)

    async def list_grouped_actions(
        self, view: ActionFilter, group: str, group_id: str | None
    ) -> tuple[Action, ...]:
        actions = await self.list_actions(view)
        return tuple(
            action
            for action in actions
            if (group == "unassigned" and action.project is None)
            or (
                group == "project"
                and action.project is not None
                and action.project.public_id == group_id
            )
            or (
                group == "area"
                and action.project is not None
                and action.project.area_public_id == group_id
            )
            or (group == "tag" and any(tag_key(tag) == group_id for tag in action.tags))
            or (
                group == "person"
                and action.person is not None
                and person_key(action.person) == group_id
            )
        )

    async def count_grouped_actions(
        self, view: ActionFilter, group: str, group_id: str | None
    ) -> int:
        return len(await self.list_grouped_actions(view, group, group_id))

    async def create_action(
        self,
        edit: ActionEdit,
        steps: Sequence[StepEdit],
        repeat: RepeatRule | None = None,
        deadline: DeadlineChange | None = None,
        *,
        command_id: str | None = None,
    ) -> Action:
        self.repeats.append(repeat)
        self.deadlines.append(deadline)
        await self._act("create_action", edit, steps)
        return make_action(title=edit.title, notes=edit.notes, target_date=edit.target_date)

    async def undo_action_status(self, public_id: str, revision: int) -> Action:
        await self._act("undo_action_status", public_id, revision)
        return make_action(public_id=public_id, revision=revision + 1)

    async def save_action(
        self,
        public_id: str,
        revision: int,
        edit: ActionEdit,
        steps: Sequence[StepEdit] | None = None,
        repeat: RepeatEdit | None = None,
        deadline: DeadlineChange | None = None,
    ) -> Action:
        self.repeats.append(repeat)
        self.deadlines.append(deadline)
        await self._act("save_action", public_id, revision, edit, steps)
        return make_action(title=edit.title, revision=revision + 1)

    def _changed_action(
        self, public_id: str, revision: int, change: Callable[[Action], dict[str, object]]
    ) -> Action:
        """The listed action as ``change`` leaves it, one revision on and kept in its list for
        the next refresh; a new one when none is listed."""
        for view, actions in self.actions.items():
            for action in actions:
                if action.public_id == public_id:
                    updated = action.model_copy(update=change(action) | {"revision": revision + 1})
                    self.actions[view] = tuple(
                        updated if item is action else item for item in actions
                    )
                    return updated
        return make_action(public_id=public_id, revision=revision + 1)

    async def set_step_done(
        self, public_id: str, revision: int, step_id: int, done: bool
    ) -> Action:
        await self._act("set_step_done", public_id, revision, step_id, done)
        done_at = datetime(2026, 9, 28, 15, tzinfo=UTC) if done else None
        return self._changed_action(
            public_id,
            revision,
            lambda action: {
                "steps": tuple(
                    step.model_copy(update={"done": done, "done_at_utc": done_at})
                    if step.step_id == step_id
                    else step
                    for step in action.steps
                )
            },
        )

    async def add_step(self, public_id: str, revision: int, text: str) -> Action:
        await self._act("add_step", public_id, revision, text)
        return self._changed_action(
            public_id,
            revision,
            lambda action: {
                "steps": (
                    *action.steps,
                    ActionStep(
                        step_id=max((step.step_id for step in action.steps), default=0) + 1,
                        position=len(action.steps),
                        text=text,
                        done=False,
                    ),
                )
            },
        )

    async def complete_action(self, public_id: str, revision: int) -> Action:
        await self._act("complete_action", public_id, revision)
        return make_action(revision=revision + 1, repeat=self.closed_repeat)

    async def skip_action(self, public_id: str, revision: int) -> Action:
        await self._act("skip_action", public_id, revision)
        return make_action(revision=revision + 1, repeat=self.closed_repeat)

    async def reopen_action(self, public_id: str, revision: int) -> Action:
        await self._act("reopen_action", public_id, revision)
        return make_action(revision=revision + 1)

    async def delete_action(self, public_id: str, revision: int) -> None:
        await self._act("delete_action", public_id, revision)

    async def restore_action(self, public_id: str) -> Action:
        await self._act("restore_action", public_id)
        return make_action()

    async def cached_accounts(self) -> tuple[CachedAccount, ...]:
        return (CachedAccount(account_id=1, email_address="owner@example.com"),)

    async def cached_messages(self, account_id: int, day: date, offset: int = 0) -> CachedMailPage:
        return CachedMailPage(
            account=(await self.cached_accounts())[0],
            local_date=day,
            timezone_name="UTC",
            messages=(make_message(),),
            offset=offset,
        )

    async def get_preferences(self) -> DesktopPreferences:
        return self.preferences

    async def save_preferences(self, preferences: DesktopPreferences) -> None:
        self.preferences = preferences

    async def get_owner_preferences(self) -> OwnerPreferences:
        if self.owner_fail is not None:
            raise self.owner_fail
        return self.owner_preferences

    async def save_owner_preferences(
        self, edit: PreferencesEdit, revision: int
    ) -> OwnerPreferences:
        self.owner_saves.append((edit, revision))
        if revision != self.owner_preferences.revision:
            raise PreferencesConflictError()
        self.owner_preferences = OwnerPreferences(
            **edit.model_dump(), revision=revision + 1, updated_at_utc=datetime.now(UTC)
        )
        return self.owner_preferences

    async def reset_owner_preferences(self) -> OwnerPreferences:
        self.owner_fail = None
        self.owner_preferences = OwnerPreferences(
            revision=self.owner_preferences.revision + 1, updated_at_utc=datetime.now(UTC)
        )
        return self.owner_preferences

    async def save_key(self, key: SecretStr) -> None:
        self.key_value = key

    async def remove_key(self) -> None:
        self.key_value = None

    async def revoke_consent(self) -> int:
        self.revoked = True
        return 1

    async def connect(self, *, silent_only: bool) -> str:
        if self.connect_fail:
            raise self.connect_fail
        return "owner@example.com"

    async def ai_status(self) -> str:
        return "AI: configured"

    async def disconnect(self) -> None:
        # The one Google sign-in (ADR 0019): Calendar and its saved events go with Gmail.
        self.calendar_permission = None
        self.google_events = []
        self.google_coverage = None

    async def generate(
        self,
        gate: ConsentGate,
        review: ShortlistGate,
        cancel: asyncio.Event,
        progress: Callable[[SyncProgress], None],
        local_date: date | None = None,
    ) -> BriefRunResult:
        self.calls += 1
        self.generated_days.append(local_date)
        self.started.set()
        try:
            if self.fail:
                raise self.fail
            self.selected = await review.review(
                tuple(
                    RankedMessage(
                        message=make_message(provider_message_id=key), score=50, reasons=()
                    )
                    for key in self.candidates
                ),
                tuple(key for key in self.candidates if key not in self.blocked),
                blocked_ids=self.blocked,
                outside_ids=self.outside,
                declined_ids=self.declined,
                limit=self.limit,
            )
            self.approved = await gate.confirm(
                TransmissionPreview(
                    provider_name="groq",
                    model_name="test-model",
                    message_count=1,
                    truncated_count=0,
                    reused_count=0,
                    first_use=True,
                    body_character_limit=4000,
                    privacy_notice="Enable Zero Data Retention.",
                )
            )
            digest = self.saved
            if local_date is not None:
                digest = self.saved.model_copy(update={"local_date": local_date})
                self.briefs[(digest.account_id, local_date)] = digest
            return BriefRunResult(
                status=BriefStatus.SAVED if self.approved else BriefStatus.CONSENT_DECLINED,
                sync=self.sync,
                digest=digest if self.approved else None,
                proposals_created=self.proposals_created,
            )
        finally:
            await asyncio.sleep(0)
            self.cleaned = True

    async def generate_automatic(
        self, cancel: asyncio.Event, progress: Callable[[SyncProgress], None]
    ) -> BriefRunResult:
        self.automatic_calls += 1
        window = self.window
        if window is not None:  # Whether a review or consent panel is ever showing.
            self.automatic_panels.append(
                (window.review_panel.isVisible(), window.consent_panel.isVisible())
            )
        if self.automatic_hold is not None:
            await self.automatic_hold.wait()
        result = self.automatic_result
        if isinstance(result, Exception):
            raise result
        return result or BriefRunResult(
            status=BriefStatus.READY_FOR_REVIEW, sync=self.sync, ready=2
        )

    async def auto_send_status(self, account_email: str | None) -> AutoSendStatus | None:
        self.permission_accounts.append(account_email)
        if self.permission_fail is not None:
            raise self.permission_fail
        return self.permission

    async def set_auto_send(self, limit: int, account_email: str | None) -> AutoSendStatus | None:
        self.permission_accounts.append(account_email)
        self.permission_saves.append(limit)
        if self.permission is None:
            raise ConfigurationError(NO_CONSENT)
        stamp = datetime(2026, 9, 30, 14, tzinfo=UTC) if limit else None
        self.permission = self.permission.model_copy(
            update={"limit": limit, "granted_at_utc": stamp}
        )
        return self.permission

    async def list_briefs(self) -> tuple[SavedBriefSummary, ...]:
        everything = {(self.saved.account_id, self.saved.local_date): self.saved, **self.briefs}
        return tuple(
            SavedBriefSummary(
                account_email=digest.account_id,
                local_date=digest.local_date,
                timezone_name=digest.timezone_name,
                status=digest.status,
                generated_at_utc=digest.generated_at_utc,
                item_count=len(digest.items),
            )
            for _, digest in sorted(everything.items(), key=lambda item: item[0][1], reverse=True)
        )

    async def load_brief(self, account_email: str, local_date: date) -> DailyDigest | None:
        if (account_email, local_date) == (self.saved.account_id, self.saved.local_date):
            return self.saved
        return self.briefs.get((account_email, local_date))

    async def missed_days(self, account_email: str) -> tuple[date, ...]:
        return self.missed

    # The calendar (ADR 0018): events by public ID, the action dates every range shows, and
    # each call. event_fail makes every event call raise.
    def _event_call(self, *call: object) -> None:
        self.event_calls.append(call)
        if self.event_fail is not None:
            raise self.event_fail

    async def calendar_range(
        self, first_day: date, last_day: date, zone: ZoneInfo
    ) -> CalendarRange:
        self._event_call("calendar_range", first_day, last_day)
        return self._range(first_day, last_day, zone)

    async def today_summary(self, day: date, zone: ZoneInfo, now: datetime) -> DaySummary:
        """Built from the same actions and events by the real rules, recording no other
        call; day_fail makes it raise."""
        self.day_calls.append(day)
        if self.day_fail is not None:
            raise self.day_fail
        actions = [
            *self.actions.get(ActionFilter.OPEN, ()),
            *self.actions.get(ActionFilter.WAITING, ()),
        ]
        all_actions = {a.public_id: a for rows in self.actions.values() for a in rows}
        plan = self.focus_plans.get(day, DayPlan(day=day))
        plan = plan.model_copy(
            update={
                "items": tuple(
                    item.model_copy(update={"action": all_actions.get(item.task_public_id)})
                    for item in plan.items
                )
            }
        )
        selected = {item.task_public_id for item in plan.items}
        return DaySummary(
            day=day,
            attention=needs_attention(
                (action for action in actions if action.public_id not in selected),
                today=day,
                zone=zone,
                now=now,
            ),
            replies=new_replies(actions),
            calendar=self._range(day, day, zone),
            focus=plan,
        )

    async def weekly_review(self, week: date, zone: ZoneInfo) -> WeeklyReview:
        """The real still-open rules over these actions; day_fail makes it raise."""
        self.review_calls.append(week)
        if self.day_fail is not None:
            raise self.day_fail
        last = week + timedelta(days=6)
        actions = [
            *self.actions.get(ActionFilter.OPEN, ()),
            *self.actions.get(ActionFilter.WAITING, ()),
        ]
        focus = {
            item.task_public_id: day
            for day, plan in sorted(self.focus_plans.items())
            if week <= day <= last
            for item in plan.items
        }
        now = utc_now()
        listed, waiting = still_open(actions, focus, last, zone, now)
        following = last + timedelta(days=1)
        return WeeklyReview(
            week_start=week,
            zone=zone.key,
            captured_at_utc=now,
            still_open=listed,
            waiting=waiting,
            next_week=overview(self._range(following, following + timedelta(days=6), zone), zone),
            record=self.week_records.get(week),
        )

    def _week_record(
        self, week: date, revision: int | None, **changes: object
    ) -> WeeklyReviewRecord:
        found = self.week_records.get(week)
        if (None if found is None else found.revision) != revision:
            raise WeeklyReviewConflictError()
        base = found or WeeklyReviewRecord(week_start=week, revision=1)
        record = base.model_copy(
            update={**changes, "revision": 1 if found is None else found.revision + 1}
        )
        self.week_records[week] = record
        return record

    async def mark_week_reviewed(
        self, week: date, revision: int | None, reviewed: bool
    ) -> WeeklyReviewRecord:
        return self._week_record(week, revision, reviewed_at_utc=utc_now() if reviewed else None)

    async def attach_week_reflection(
        self, week: date, revision: int | None, note_public_id: str
    ) -> WeeklyReviewRecord:
        return self._week_record(week, revision, reflection_note_public_id=note_public_id)

    async def focus_candidates(self, day: date, text: str = "") -> tuple[Action, ...]:
        selected = {
            item.task_public_id for item in self.focus_plans.get(day, DayPlan(day=day)).items
        }
        return tuple(
            a
            for view in (ActionFilter.OPEN, ActionFilter.WAITING)
            for a in self.actions.get(view, ())
            if text.casefold() in a.title.casefold() and a.public_id not in selected
        )[:50]

    async def day_plans(self, first: date, last: date) -> tuple[DayPlan, ...]:
        self.day_plan_calls.append((first, last))
        if self.day_fail is not None:
            raise self.day_fail
        return tuple(
            self.focus_plans.get(first + timedelta(days=offset))
            or DayPlan(day=first + timedelta(days=offset))
            for offset in range((last - first).days + 1)
        )

    async def select_day_task(
        self, day: date, zone: ZoneInfo, task_id: str, revision: int
    ) -> DayPlan:
        plan = self.focus_plans.get(day, DayPlan(day=day))
        if any(item.task_public_id == task_id for item in plan.items):
            return plan
        task = await self.get_action(task_id)
        item = DayPlanItem(
            public_id=str(uuid4()), task_public_id=task_id, position=len(plan.items), action=task
        )
        result = plan.model_copy(
            update={"revision": plan.revision + 1, "items": (*plan.items, item)}
        )
        self.focus_plans[day] = result
        return result

    async def deselect_day_task(self, day: date, item_id: str, revision: int) -> DayPlan:
        plan = self.focus_plans[day]
        result = plan.model_copy(
            update={
                "revision": plan.revision + 1,
                "items": tuple(item for item in plan.items if item.public_id != item_id),
            }
        )
        self.focus_plans[day] = result
        return result

    async def reorder_day_tasks(
        self, day: date, item_ids: tuple[str, ...], revision: int
    ) -> DayPlan:
        plan = self.focus_plans[day]
        by_id = {item.public_id: item for item in plan.items}
        result = plan.model_copy(
            update={"revision": plan.revision + 1, "items": tuple(by_id[key] for key in item_ids)}
        )
        self.focus_plans[day] = result
        return result

    def _range(self, first_day: date, last_day: date, zone: ZoneInfo) -> CalendarRange:
        live = [
            event
            for key, event in self.events.items()
            if key not in self.deleted_events
            and event.days(zone)[0] <= last_day
            and event.days(zone)[1] >= first_day
        ]
        return CalendarRange(
            first_day=first_day,
            last_day=last_day,
            events=tuple(sorted(live, key=CalendarEvent.sort_key)),
            markers=tuple(m for m in self.markers if first_day <= m.day <= last_day),
            google_events=tuple(
                event
                for event in self.google_events
                if event.days(zone)[0] <= last_day and event.days(zone)[1] >= first_day
            ),
            google_coverage=self.google_coverage,
            hours=self.hours,
            blocks=tuple(
                sorted(
                    (
                        block
                        for key, block in self.blocks.items()
                        if key not in self.unscheduled_blocks
                        and block.days(zone)[0] <= last_day
                        and block.days(zone)[1] >= first_day
                    ),
                    key=ScheduledBlock.sort_key,
                )
            ),
            focus=self._focus_days(first_day, last_day),
        )

    def _focus_days(self, first_day: date, last_day: date) -> tuple[FocusDay, ...]:
        """The focus tasks the owner does, live and open, as EventService.list_range reads
        them (ADR 0030)."""
        open_tasks = {
            action.public_id: action for action in self.actions.get(ActionFilter.OPEN, ())
        }
        found = []
        for day, plan in sorted(self.focus_plans.items()):
            tasks = tuple(
                FocusTask(
                    action_public_id=item.task_public_id,
                    estimate_minutes=open_tasks[item.task_public_id].estimate_minutes,
                )
                for item in plan.items
                if item.task_public_id in open_tasks
            )
            if first_day <= day <= last_day and tasks:
                found.append(FocusDay(day=day, tasks=tasks))
        return tuple(found)

    # Work blocks, as WorkBlockService keeps them: own revisions, open tasks only.

    def _block_call(self, *call: object) -> None:
        self.block_calls.append(call)
        if self.block_fail is not None:
            raise self.block_fail

    def _live_block(self, public_id: str, revision: int | None) -> ScheduledBlock:
        from mailbrief.services.work_blocks import BlockConflictError, BlockNotFoundError

        block = self.blocks.get(public_id)
        if block is None or public_id in self.unscheduled_blocks:
            raise BlockNotFoundError("That scheduled time was not found.")
        if revision is not None and block.block.revision != revision:
            raise BlockConflictError("The scheduled time changed since it was loaded.")
        return block

    def _block_saved(self, block: ScheduledBlock, previous: BlockTime | None = None) -> BlockSaved:
        return BlockSaved(block=block.block, previous=previous)

    def _timed(self, block: ScheduledBlock, revision: int, time: BlockTime) -> ScheduledBlock:
        stored = block.block.model_copy(
            update={
                "starts_at_utc": time.starts_at_utc,
                "ends_at_utc": time.ends_at_utc,
                "time_zone": time.time_zone,
                "revision": revision,
            }
        )
        return block.model_copy(update={"block": stored})

    async def open_task_choices(self, text: str = "") -> tuple[TaskChoice, ...]:
        self.block_calls.append(("open_task_choices", text))
        return self.open_task_list

    async def schedule_block(self, action_public_id: str, time: BlockTime) -> BlockSaved:
        self._block_call("schedule_block", action_public_id, time)
        action = await self.get_action(action_public_id)
        public_id = f"00000000-0000-4000-9000-{len(self.blocks) + 1:012d}"
        stored = WorkBlock(
            public_id=public_id,
            action_public_id=action_public_id,
            starts_at_utc=time.starts_at_utc,
            ends_at_utc=time.ends_at_utc,
            time_zone=time.time_zone,
            revision=1,
            created_at_utc=datetime(2026, 9, 4, 12, tzinfo=UTC),
            updated_at_utc=datetime(2026, 9, 4, 12, tzinfo=UTC),
        )
        self.blocks[public_id] = ScheduledBlock(
            block=stored, action_title=action.title, action_status=action.status
        )
        return self._block_saved(self.blocks[public_id])

    async def move_block(self, public_id: str, revision: int, time: BlockTime) -> BlockSaved:
        self._block_call("move_block", public_id, revision, time)
        block = self._live_block(public_id, revision)
        self.blocks[public_id] = self._timed(block, revision + 1, time)
        return self._block_saved(self.blocks[public_id], block.block.time)

    async def undo_block_move(
        self, public_id: str, revision: int, previous: BlockTime
    ) -> BlockSaved:
        self._block_call("undo_block_move", public_id, revision, previous)
        block = self._live_block(public_id, revision)
        self.blocks[public_id] = self._timed(block, revision + 1, previous)
        return self._block_saved(self.blocks[public_id])

    async def unschedule_block(self, public_id: str, revision: int) -> WorkBlock:
        self._block_call("unschedule_block", public_id, revision)
        block = self._live_block(public_id, revision)
        self.blocks[public_id] = self._timed(block, revision + 1, block.block.time)
        self.unscheduled_blocks.add(public_id)
        return self.blocks[public_id].block

    async def restore_block(self, public_id: str) -> BlockSaved:
        from mailbrief.services.work_blocks import BlockNotFoundError

        self._block_call("restore_block", public_id)
        block = self.blocks.get(public_id)
        if block is None:
            raise BlockNotFoundError("That scheduled time was not found.")
        if public_id in self.unscheduled_blocks:
            self.unscheduled_blocks.discard(public_id)
            block = self._timed(block, block.block.revision + 1, block.block.time)
            self.blocks[public_id] = block
        return self._block_saved(block)

    async def lock_block(self, public_id: str, revision: int, locked: bool) -> BlockSaved:
        block = self._live_block(public_id, revision)
        updated = block.block.model_copy(update={"locked": locked, "revision": revision + 1})
        self.blocks[public_id] = block.model_copy(update={"block": updated})
        return self._block_saved(self.blocks[public_id])

    async def working_hours(self) -> WorkingHours:
        self.hours_calls.append(("working_hours",))
        if self.hours_fail is not None:
            raise self.hours_fail
        return self.hours

    async def save_working_hours(self, edit: HoursEdit, revision: int) -> WorkingHours:
        from mailbrief.services.availability import HoursConflictError

        self.hours_calls.append(("save_working_hours", edit, revision))
        if revision != self.hours.revision:
            raise HoursConflictError()
        self.hours = WorkingHours(
            days=edit.days, buffer_minutes=edit.buffer_minutes, revision=revision + 1
        )
        return self.hours

    async def next_free(
        self, after: datetime, length_minutes: int, zone: ZoneInfo
    ) -> datetime | None:
        self.hours_calls.append(("next_free", after, length_minutes))
        return self.free_at

    async def unscheduled_tasks(self, today: date, zone: ZoneInfo) -> UnscheduledTasks:
        self.hours_calls.append(("unscheduled_tasks", today))
        return self.unscheduled

    def _stored_event(self, public_id: str, revision: int, edit: EventEdit) -> CalendarEvent:
        return CalendarEvent(
            public_id=public_id,
            revision=revision,
            created_at_utc=datetime(2026, 9, 4, 12, tzinfo=UTC),
            updated_at_utc=datetime(2026, 9, 4, 12, tzinfo=UTC),
            **edit.model_dump(),
        )

    async def create_event(self, edit: EventEdit) -> CalendarEvent:
        self._event_call("create_event", edit)
        public_id = f"00000000-0000-4000-8000-{len(self.events) + 1:012d}"
        self.events[public_id] = self._stored_event(public_id, 1, edit)
        return self.events[public_id]

    def _live_event(self, public_id: str, revision: int | None) -> CalendarEvent:
        event = self.events.get(public_id)
        if event is None or public_id in self.deleted_events:
            raise EventNotFoundError("That event was not found.")
        if revision is not None and event.revision != revision:
            raise EventConflictError("The event changed since it was loaded.")
        return event

    async def save_event(self, public_id: str, revision: int, edit: EventEdit) -> CalendarEvent:
        self._event_call("save_event", public_id, revision, edit)
        self._live_event(public_id, revision)
        self.events[public_id] = self._stored_event(public_id, revision + 1, edit)
        return self.events[public_id]

    async def delete_event(self, public_id: str, revision: int) -> None:
        self._event_call("delete_event", public_id, revision)
        event = self._live_event(public_id, revision)
        self.events[public_id] = event.model_copy(update={"revision": revision + 1})
        self.deleted_events.add(public_id)

    async def restore_event(self, public_id: str) -> CalendarEvent:
        self._event_call("restore_event", public_id)
        if public_id not in self.events:
            raise EventNotFoundError("That event was not found.")
        if public_id in self.deleted_events:
            self.deleted_events.discard(public_id)
            event = self.events[public_id]
            self.events[public_id] = event.model_copy(update={"revision": event.revision + 1})
        return self.events[public_id]

    def _calendar_call(self, *call: object) -> None:
        self.calendar_calls.append(call)
        if self.calendar_fail is not None:
            raise self.calendar_fail

    async def calendar_allowed(self) -> bool | None:
        return self.calendar_permission

    async def allow_calendar(self) -> bool:
        self._calendar_call("allow_calendar")
        self.calendar_permission = self.calendar_grants
        return self.calendar_permission

    async def sync_calendar(self, around: date, zone: ZoneInfo) -> CalendarSyncResult:
        self._calendar_call("sync_calendar", around)
        if self.calendar_permission is False:
            raise CalendarNotAllowedError("Google Calendar isn't allowed yet.")
        first, last = sync_window(around)
        self.google_coverage = GoogleCoverage(
            first_day=first, last_day=last, synced_at_utc=self.calendar_now, time_zone=zone.key
        )
        return self.calendar_result

    async def prepare_planning(
        self, options: PlanningOptions, first_day: date, zone: ZoneInfo
    ) -> PreparedPlan:
        self.planning_calls.append(("prepare", options, first_day))
        if self.planning_fail is not None:
            raise self.planning_fail
        request = CalendarPlanningRequest(
            instruction=options.instruction,
            now_local="2026-09-04 08:00 (Friday)",
            time_zone=zone.key,
            window_first=first_day,
            window_last=first_day + timedelta(days=27),
            events=(),
        )
        preview = PlanningPreview(
            provider="groq",
            model="test-model",
            privacy_notice="Groq processes the request under its terms.",
            first_use=self.planning_first_use,
            lines=(PreviewLine(label="Your 0 events: titles and times", characters=2),),
        )
        return PreparedPlan(request, preview, zone, {}, (), ())

    async def generate_planning(
        self, plan: PreparedPlan, gate: PlanningGate, cancel: asyncio.Event
    ) -> PlanningOutcome:
        self.planning_calls.append(("generate",))
        if not await gate.request_planning_consent(plan.preview):
            return PlanningOutcome(status=PlanningStatus.DECLINED)
        if self.planning_hold is not None:
            try:
                await self.planning_hold.wait()
            except asyncio.CancelledError:
                self.planning_calls.append(("cancelled",))
                raise
        return self.planning_outcome

    async def apply_calendar_changes(self, changes: Sequence[EventChange]) -> AppliedBatch:
        self.planning_calls.append(("apply", tuple(changes)))
        if self.apply_fail is not None:
            raise self.apply_fail
        applied = []
        for number, change in enumerate(changes, start=1):
            if change.kind is ChangeKind.CREATE:
                applied.append(
                    AppliedChange(
                        kind=change.kind,
                        public_id=f"00000000-0000-4000-8000-{900 + number:012d}",
                        revision=1,
                    )
                )
            else:
                assert change.event is not None
                applied.append(
                    AppliedChange(
                        kind=change.kind,
                        public_id=change.event.public_id,
                        revision=change.event.revision + 1,
                        previous=change.event.edit() if change.kind is ChangeKind.UPDATE else None,
                    )
                )
        return AppliedBatch(changes=tuple(applied))

    async def undo_calendar_changes(self, batch: AppliedBatch) -> None:
        self.planning_calls.append(("undo",))
        self.undone.append(batch)

    async def prepare_breakdown(self, public_id: str, options: BreakdownOptions) -> BreakdownPlan:
        self.breakdown_calls.append(("prepare", public_id, options))
        if self.breakdown_fail is not None:
            raise self.breakdown_fail
        listed = [
            a for actions in self.actions.values() for a in actions if a.public_id == public_id
        ]
        task = listed[0] if listed else make_action(public_id=public_id)
        request = BreakdownRequest(
            request_key="k1",
            title=task.title,
            today=date(2026, 9, 4),
            instruction=options.instruction,
        )
        preview = BreakdownPreview(
            provider="groq",
            model="test-model",
            privacy_notice="Groq processes the request under its terms.",
            first_use=self.breakdown_first_use,
            email_source=bool(task.sources),
            lines=(
                PreviewLine(
                    label="Always: the task's title, today's date and your instruction",
                    characters=len(task.title) + 10 + len(options.instruction),
                ),
            ),
        )
        return BreakdownPlan(
            generation_id="00000000-0000-4000-8000-000000000777",
            task_public_id=public_id,
            read_revision=task.revision,
            free_slots=30 - len(task.steps),
            prompt_version="test-1",
            existing=frozenset(),
            request=request,
            preview=preview,
        )

    async def run_breakdown(
        self, plan: BreakdownPlan, gate: BreakdownGate, cancel: asyncio.Event
    ) -> BreakdownOutcome:
        self.breakdown_calls.append(("run",))
        if not await gate.request_breakdown_consent(plan.preview):
            return BreakdownOutcome(status=BreakdownStatus.DECLINED)
        if self.breakdown_hold is not None:
            try:
                await self.breakdown_hold.wait()
            except asyncio.CancelledError:
                self.breakdown_calls.append(("cancelled",))
                raise
        self.breakdown_first_use = False
        self.owner_uses = (*(use for use in self.owner_uses if use != "breakdown"), "breakdown")
        if self.breakdown_status is not BreakdownStatus.PROPOSED:
            return BreakdownOutcome(status=self.breakdown_status, error_code=self.breakdown_error)
        return BreakdownOutcome(
            status=BreakdownStatus.PROPOSED,
            proposal=BreakdownProposal(
                generation_id=plan.generation_id,
                task_public_id=plan.task_public_id,
                read_revision=plan.read_revision,
                steps=self.breakdown_steps,
                missing_context=self.breakdown_missing,
                free_slots=plan.free_slots,
            ),
        )

    async def close_breakdown(
        self, plan: BreakdownPlan, ending: BreakdownEnding, error_code: str | None = None
    ) -> None:
        self.breakdown_calls.append(("close", plan.generation_id, ending))
        if error_code is not None:
            self.breakdown_calls.append(("close_code", error_code))

    async def apply_breakdown(
        self, proposal: BreakdownProposal, kept: Sequence[KeptStep]
    ) -> BreakdownApplied:
        self.breakdown_calls.append(("apply", tuple(kept)))
        if self.breakdown_apply_fail is not None:
            raise self.breakdown_apply_fail

        def added(action: Action) -> dict[str, object]:
            first = max((step.step_id for step in action.steps), default=0) + 1
            return {
                "steps": (
                    *action.steps,
                    *(
                        ActionStep(
                            step_id=first + offset,
                            position=len(action.steps) + offset,
                            text=step.text,
                            done=False,
                        )
                        for offset, step in enumerate(kept)
                    ),
                )
            }

        return BreakdownApplied(
            action=self._changed_action(proposal.task_public_id, proposal.read_revision, added),
            generation_id=proposal.generation_id,
            added=len(kept),
        )

    async def dismiss_breakdown(self, generation_id: str) -> None:
        self.breakdown_calls.append(("dismiss", generation_id))

    async def undo_breakdown(self, generation_id: str, revision: int) -> Action:
        self.breakdown_calls.append(("undo", generation_id, revision))
        return make_action(revision=revision + 1)

    async def owner_consents(self) -> tuple[str, ...]:
        return self.owner_uses

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def window(qtbot: QtBot) -> MainWindow:
    result = MainWindow(FakeBackend())
    qtbot.addWidget(result)
    return result


async def finish(window: MainWindow) -> None:
    assert window.task is not None
    await window.task


async def test_offline_startup_restores_saved_content(window: MainWindow) -> None:
    assert isinstance(window.backend, FakeBackend)
    window.backend.connect_fail = ProviderError("private exception")
    window.start(window.initialize)
    await finish(window)
    assert "private subject" in shown_text(window)
    assert "offline" in window.connection.text()
    assert window.ai.text() == "AI: configured"
    assert window.generate_button.isEnabled()
    assert "private exception" not in window.status.text()


async def test_review_consent_and_repeat_run(window: MainWindow) -> None:
    window.start(window.initialize)
    await finish(window)
    window.generate_button.click()
    await asyncio.sleep(0)
    assert not window.review_panel.isHidden()
    assert not window.connect_button.isEnabled()
    assert not window.generate_button.isEnabled()
    window.start(window._generate)
    window.review_button.click()
    await asyncio.sleep(0)
    assert not window.consent_panel.isHidden()
    assert "4,000" in window.disclosure.text()
    assert "credentials" in window.disclosure.text()
    window.approve_button.click()
    await finish(window)
    assert isinstance(window.backend, FakeBackend)
    assert window.backend.calls == 1
    assert window.backend.selected == ("message-1",)
    assert window.backend.approved
    assert "Brief saved" in window.status.text()
    window.generate_button.click()
    await asyncio.sleep(0)
    window.cancel_button.click()
    await finish(window)
    assert window.backend.calls == 2
    assert window.backend.cleaned
    assert "Cancelled" in window.status.text()


async def test_unchecked_messages_are_excluded_and_decline_is_explicit(window: MainWindow) -> None:
    assert isinstance(window.backend, FakeBackend)
    window.backend.candidates = ("message-1", "message-2")
    await window.initialize()
    window.start(window._generate)
    await asyncio.sleep(0)
    item = window.shortlist.item(1)
    assert item is not None
    item.setCheckState(Qt.CheckState.Unchecked)
    window.review_button.click()
    await asyncio.sleep(0)
    window.decline_button.click()
    await finish(window)
    assert window.backend.selected == ("message-1",)
    assert not window.backend.approved
    assert "declined" in window.status.text()
    assert "private subject" in shown_text(window)


async def test_continue_needs_at_least_one_message(window: MainWindow) -> None:
    """Continuing with nothing would save an empty brief over today's saved one."""
    await window.initialize()
    window.start(window._generate)
    await asyncio.sleep(0)
    item = window.shortlist.item(0)
    assert item is not None
    item.setCheckState(Qt.CheckState.Unchecked)

    assert not window.review_button.isEnabled()
    assert "at least one" in window.status.text()
    window._accept_review()  # Even a direct call cannot continue with nothing selected.
    await asyncio.sleep(0)
    assert not window.review_panel.isHidden()
    assert window.task is not None and not window.task.done()

    item.setCheckState(Qt.CheckState.Checked)
    assert window.review_button.isEnabled()
    window.review_button.click()
    await asyncio.sleep(0)
    window.decline_button.click()
    await finish(window)
    assert isinstance(window.backend, FakeBackend)
    assert window.backend.selected == ("message-1",)


@pytest.mark.parametrize("stage", ["before_start", "review", "consent"])
async def test_shutdown_cancels_once_and_cleans_resources(window: MainWindow, stage: str) -> None:
    window.start(window._generate)
    if stage != "before_start":
        await asyncio.sleep(0)
    if stage == "consent":
        window.review_button.click()
        await asyncio.sleep(0)
    window.close()
    await window.shutdown()
    assert isinstance(window.backend, FakeBackend)
    assert window.backend.closed
    if stage != "before_start":
        assert window.backend.cleaned
    assert window.task is not None and window.task.done()


@pytest.mark.parametrize(
    "error",
    [AuthenticationRequiredError("secret"), ProviderError("secret"), RuntimeError("secret")],
)
async def test_failed_refresh_preserves_brief_and_hides_exception(
    window: MainWindow,
    error: Exception,
) -> None:
    await window.initialize()
    before = shown_text(window)
    assert isinstance(window.backend, FakeBackend)
    window.backend.fail = error
    window.start(window._generate)
    await finish(window)
    assert shown_text(window) == before
    assert "secret" not in window.status.text()
    assert window.generate_button.isEnabled()


async def test_links_only_open_explicit_saved_gmail_source(
    window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await window.initialize()
    opened = Mock(return_value=True)
    monkeypatch.setattr(QDesktopServices, "openUrl", opened)
    assert '<a href="https://evil.example">private subject</a>' in shown_text(window)
    detail(window).source_requested.emit("https://evil.example")
    opened.assert_not_called()
    assert isinstance(window.backend, FakeBackend)
    detail(window).source_requested.emit(str(window.backend.saved.items[0].source_url))
    assert opened.call_count == 1
    assert "authuser=owner%40example.com" in opened.call_args.args[0].toString()


@pytest.mark.parametrize(
    "precision, expected",
    [
        (DeadlinePrecision.DATE, "Due Fri Sep 4"),
        (DeadlinePrecision.DATETIME, "Due Fri Sep 4, 21:00"),
    ],
)
async def test_brief_displays_resolved_deadline(
    window: MainWindow,
    precision: DeadlinePrecision,
    expected: str,
) -> None:
    assert isinstance(window.backend, FakeBackend)
    digest = window.backend.saved.model_copy(
        update={
            "items": (
                make_digest_item(deadline_precision=precision, deadline_date=date(2026, 9, 4)),
            )
        }
    )
    window.workspace.show_digest(digest, owner_zone=window.zone, today=digest.local_date)
    assert expected in shown_text(window)


@pytest.mark.parametrize(
    "code, expected",
    [
        ("PERMISSION_DENIED", "Disconnect and reconnect"),
        ("PROVIDER_ERROR", "offline"),
        ("RATE_LIMITED", "retry later"),
        # What a real sync ends with when Gmail drops, stalls or fails partway.
        ("PROVIDER_RESPONSE_ERROR", "unusable reply"),
        ("SYNC_RUN_TIMEOUT", "took too long"),
        ("METADATA_ITEMS_FAILED", "may be missing"),
        ("UNKNOWN_ERROR", "stopped unexpectedly"),
        ("AI_AUTH_FAILED", "Replace it in Settings"),
        ("AI_NETWORK_BLOCKED", "home or mobile"),
        ("AI_USAGE_LIMIT", "fewer messages"),
        ("AI_RATE_LIMITED", "retry later"),
    ],
)
@pytest.mark.parametrize("partial", [False, True])
async def test_failure_guidance(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, code: str, expected: str, partial: bool
) -> None:
    assert isinstance(window.backend, FakeBackend)
    result = BriefRunResult(
        status=BriefStatus.SAVED if partial else BriefStatus.SYNC_FAILED,
        sync=window.backend.sync.model_copy(update={"error_code": code}),
        error_code=code,
        digest=window.backend.saved.model_copy(update={"status": DigestStatus.PARTIAL})
        if partial
        else None,
    )
    monkeypatch.setattr(window.backend, "generate", AsyncMock(return_value=result))
    window.start(window._generate)
    await finish(window)
    assert window.status.text().count(expected) == 1


_REFRESH_FAILED = "Refresh failed. The displayed saved brief is unchanged."
# What Sync and review says for each way a run can end without saving a brief.
_UNSAVED = {
    BriefStatus.CANCELLED: "Cancelled. The displayed saved brief is unchanged.",
    BriefStatus.CONSENT_DECLINED: "Transmission declined. No messages sent to AI in this run.",
    BriefStatus.SYNC_FAILED: _REFRESH_FAILED,
    BriefStatus.ANALYSIS_FAILED: _REFRESH_FAILED,
    # A bounded local run with nothing eligible keeps the last saved brief.
    BriefStatus.READY_FOR_REVIEW: "No eligible messages to analyze. The saved brief is unchanged.",
}


@pytest.mark.parametrize("status", list(_UNSAVED), ids=[status.value for status in _UNSAVED])
async def test_a_run_from_sync_and_review_that_saves_no_brief_says_how_it_ended(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, status: BriefStatus
) -> None:
    assert isinstance(window.backend, FakeBackend)
    result = BriefRunResult(status=status, sync=window.backend.sync)
    monkeypatch.setattr(window.backend, "generate", AsyncMock(return_value=result))

    window.start(window._generate)
    await finish(window)

    assert window.status.text() == _UNSAVED[status]


async def test_missing_ai_model_explains_why_suggestions_did_not_update(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(window.backend, FakeBackend)
    before = shown_text(window)
    saved = window.backend.saved
    connection = window.connection.text()
    monkeypatch.setattr(
        window.backend,
        "generate",
        AsyncMock(
            side_effect=ConfigurationError(
                "Set MAILBRIEF_GROQ_MODEL to a Structured Outputs model."
            )
        ),
    )
    window.start(window._generate)
    await finish(window)
    assert "No new task suggestions were generated" in window.status.text()
    assert "saved brief is unchanged" in window.status.text()
    assert "The brief's Inbox check did not run" in window.status.text()
    assert "Then retry Sync and review" in window.status.text()
    assert "Choose a Groq model" in window.status.text()
    assert "Choose a Groq model" in window.ai.text()
    assert window.backend.saved == saved and shown_text(window) == before
    assert window.connection.text() == connection


def test_every_status_but_saved_has_its_text_above() -> None:
    assert {*_UNSAVED, BriefStatus.SAVED} == set(BriefStatus)


async def test_startup_storage_failure_can_retry(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(window.backend, FakeBackend)
    monkeypatch.setattr(
        window.backend,
        "load_saved",
        AsyncMock(side_effect=[RuntimeError("SECRET"), window.backend.saved]),
    )
    window.start(window.initialize)
    await finish(window)
    assert not window.generate_button.isEnabled()
    assert "newer" in window.status.text()
    assert "SECRET" not in window.status.text()
    assert "checking" not in window.connection.text()
    assert "No saved brief yet" not in shown_text(window)
    window.retry_button.click()
    await finish(window)
    assert window.generate_button.isEnabled()
    assert window.retry_button.isHidden()


async def test_static_setup_error_is_actionable(window: MainWindow) -> None:
    from mailbrief.errors import ConfigurationError

    assert isinstance(window.backend, FakeBackend)
    message = "This is a Web OAuth client. Create a Desktop app OAuth client instead."
    window.backend.connect_fail = ConfigurationError(message)
    window.start(window._connect)
    await finish(window)
    assert window.status.text() == message
