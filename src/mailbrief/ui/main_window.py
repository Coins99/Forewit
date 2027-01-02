"""Responsive desktop workflow with explicit metadata review and cloud consent."""

import asyncio
import contextlib
import itertools
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import date, datetime, timedelta
from enum import Enum, auto
from functools import partial
from pathlib import Path
from typing import Final, Protocol, assert_never, cast
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from mailbrief.branding import DISPLAY_NAME
from mailbrief.domain.actions import (
    Action,
    ActionEdit,
    ActionFilter,
    ActionProposal,
    ActionStatus,
    DeadlineChange,
    StepEdit,
    TaskChoice,
    ThreadLink,
)
from mailbrief.domain.analysis import ActionOwnership
from mailbrief.domain.availability import UnscheduledTask, UnscheduledTasks, local_moment
from mailbrief.domain.backup import BackupMetadata
from mailbrief.domain.breakdown import (
    BreakdownApplied,
    BreakdownEnding,
    BreakdownOptions,
    BreakdownOutcome,
    BreakdownPreview,
    BreakdownProposal,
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
    PLANNING_DAYS,
    PlanningOptions,
    PlanningOutcome,
    PlanningPart,
    PlanningPreview,
    PlanningStatus,
)
from mailbrief.domain.capture import CaptureRequest
from mailbrief.domain.common import utc_now
from mailbrief.domain.day_plans import DayPlan, PlanTransfer
from mailbrief.domain.digests import (
    DailyDigest,
    DigestStatus,
    SavedBriefSummary,
    SyncProgress,
    SyncResult,
    SyncStatus,
)
from mailbrief.domain.drafting import (
    DraftContextPart,
    DraftingOptions,
    DraftingOutcome,
    DraftingPreview,
    DraftingStatus,
)
from mailbrief.domain.drafts import (
    KIND_NAMES,
    Draft,
    DraftEdit,
    DraftKind,
    DraftSummary,
    DraftVersion,
    DraftVersionInfo,
    WritingView,
    placeholders,
    still_to_fill,
)
from mailbrief.domain.events import (
    AppliedBatch,
    CalendarEvent,
    CalendarRange,
    EventChange,
    EventEdit,
    ScheduledBlock,
)
from mailbrief.domain.evidence import TaskEvidence
from mailbrief.domain.google_calendar import CalendarSyncResult, GoogleEvent, is_calendar_link
from mailbrief.domain.messages import RankedMessage
from mailbrief.domain.preferences import AnalysisMode, OwnerPreferences, PreferencesEdit
from mailbrief.domain.projects import AreaEdit, LifeArea, Project
from mailbrief.domain.recurrence import RepeatEdit, RepeatRule
from mailbrief.domain.routes import (
    BriefRoute,
    CalendarRoute,
    MailRoute,
    MessageRoute,
    NavigationStamp,
    PageRoute,
    ProjectRoute,
    Route,
    TaskRoute,
    WritingRoute,
)
from mailbrief.domain.search import SearchHit, SearchKind, SearchResults
from mailbrief.domain.today import DaySummary
from mailbrief.domain.weekly_review import WEEK_DAYS, WeeklyReview, WeeklyReviewRecord
from mailbrief.domain.work_blocks import (
    BlockSaved,
    BlockTime,
    WorkBlock,
    scheduled_time,
    suggested_minutes,
)
from mailbrief.domain.working_hours import DAY_MINUTES, HoursEdit, WorkingHours
from mailbrief.domain.workload import workload
from mailbrief.errors import ConfigurationError
from mailbrief.infra.files import write_text_atomically
from mailbrief.ports.calendar import CalendarNotAllowedError
from mailbrief.ports.errors import (
    AuthenticationRequiredError,
    ProviderError,
    ProviderPermissionError,
    ProviderRateLimitError,
)
from mailbrief.providers.local.device import assess, memory_note, total_memory_bytes
from mailbrief.providers.local.manifest import manifest_for
from mailbrief.providers.local.notices import local_notices
from mailbrief.services.actions import (
    COMPLETED_LIST_LIMIT,
    AcceptedInto,
    ActionConflictError,
    ActionCreateConflictError,
    ActionNotFoundError,
    ActionRepeatError,
    DecisionSnapshot,
    SuggestionNotFoundError,
)
from mailbrief.services.availability import HoursConflictError
from mailbrief.services.breakdown import (
    BreakdownConflictError,
    BreakdownGate,
    BreakdownNotFoundError,
    BreakdownPlan,
    BreakdownUnavailableError,
)
from mailbrief.services.brief import (
    ConsentGate,
    ShortlistGate,
    disclosure_lines,
    needs_review_sentence,
)
from mailbrief.services.calendar import resolve_timezone
from mailbrief.services.calendar_planning import PlanningGate, PreparedPlan, overlaps_for
from mailbrief.services.capture import CaptureConflictError
from mailbrief.services.consent import NO_CONSENT
from mailbrief.services.day_plans import DayPlanConflictError
from mailbrief.services.drafting import (
    DraftingContextError,
    DraftingGate,
    DraftingPlan,
)
from mailbrief.services.drafting import disclosure_lines as drafting_disclosure_lines
from mailbrief.services.drafts import (
    DraftConflictError,
    DraftNotFoundError,
    NoteCreateConflictError,
    NoteLinkError,
    SourceNotFoundError,
)
from mailbrief.services.events import EventConflictError, EventNotFoundError
from mailbrief.services.google_calendar import needs_sync
from mailbrief.services.history import BriefDateError, coverage_line
from mailbrief.services.local_setup import (
    LocalSetupError,
    SetupProgress,
    SetupState,
    SetupStatus,
    setup_lines,
)
from mailbrief.services.owner_consents import owner_consents_text
from mailbrief.services.preferences import (
    PreferencesConflictError,
    PreferencesUnavailableError,
    owner_zone,
)
from mailbrief.services.projects import ProjectConflictError
from mailbrief.services.proposals import ProposalNotFoundError
from mailbrief.services.ranking import (
    DECLINED_TEXT,
    MAX_SHORTLIST_SIZE,
    OUTSIDE_REPLY_TEXT,
    reason_text,
)
from mailbrief.services.upcoming import overview
from mailbrief.services.work_blocks import BlockConflictError, BlockNotFoundError
from mailbrief.ui.action_editor import ActionEditor
from mailbrief.ui.action_text import steps_status
from mailbrief.ui.actions_view import (
    BREAKDOWN,
    COMPLETE,
    DELETE,
    EDIT,
    EVIDENCE,
    PROPOSALS,
    REOPEN,
    SCHEDULE,
    SEEN,
    SKIP,
    ActionsPanel,
)
from mailbrief.ui.appearance import (
    Appearance,
    AppearanceStore,
    AppearanceWriter,
    ModeChoice,
    theme_mode,
)
from mailbrief.ui.auto_send_view import AutoSendDialog
from mailbrief.ui.block_editor import LENGTH as BLOCK_LENGTH
from mailbrief.ui.block_editor import BlockEditor
from mailbrief.ui.breakdown_dialog import BreakdownDialog
from mailbrief.ui.brief_detail import ACCEPT, APPLY, DISMISS, is_gmail_link
from mailbrief.ui.cached_view import CachedMailDialog
from mailbrief.ui.calendar_layout import (
    CalendarView,
    has_hours,
    month_days,
    month_start,
    shifted,
    stretched,
)
from mailbrief.ui.calendar_preview import GoogleEventDialog
from mailbrief.ui.calendar_view import ALLOW as ALLOW_CALENDAR
from mailbrief.ui.calendar_view import DELETE as DELETE_EVENT
from mailbrief.ui.calendar_view import (
    GOOGLE_ASK,
    GOOGLE_OFF,
    GOOGLE_ON,
    MOVE_BLOCK,
    NEW_BLOCK,
    OPEN_BLOCK,
    OPEN_GOOGLE,
    UNSCHEDULE_BLOCK,
    CalendarPanel,
    week_start,
)
from mailbrief.ui.calendar_view import NEW as NEW_EVENT
from mailbrief.ui.calendar_view import OPEN as OPEN_EVENT
from mailbrief.ui.calendar_view import REFRESH as REFRESH_CALENDAR
from mailbrief.ui.capture_inbox import CaptureInbox
from mailbrief.ui.capture_view import CaptureDialog
from mailbrief.ui.data_view import DataDialog
from mailbrief.ui.date_picker import set_owner_zone
from mailbrief.ui.deadline_text import day_text, moment_text, month_day
from mailbrief.ui.diagnostics import (
    configuration_guidance,
    error_guidance,
    log_automatic_run,
    log_failure,
)
from mailbrief.ui.dialog_guard import DialogGuard
from mailbrief.ui.draft_editor import DraftEditor
from mailbrief.ui.drafts_view import DELETE as DELETE_DRAFT
from mailbrief.ui.drafts_view import NEW as NEW_DRAFT
from mailbrief.ui.drafts_view import OPEN as OPEN_DRAFT
from mailbrief.ui.drafts_view import DraftsPanel
from mailbrief.ui.event_editor import EventEditor, suggested_start
from mailbrief.ui.evidence_view import EvidenceDialog
from mailbrief.ui.focus_view import FocusDialog, FocusPanel, schedule_block
from mailbrief.ui.glass.accessibility import GlassAccessibility
from mailbrief.ui.glass.preferences import Motion, Transparency
from mailbrief.ui.hairline import HairlineFrame
from mailbrief.ui.history_view import NEEDS_CONNECTION, BriefHistoryPanel
from mailbrief.ui.hours_editor import HoursEditor
from mailbrief.ui.inbox_view import INBOX_PAGE_SIZE, InboxPanel
from mailbrief.ui.inbox_view import INCOMPLETE as INBOX_INCOMPLETE
from mailbrief.ui.insights_backend import InsightsBackend
from mailbrief.ui.insights_view import InsightsPage
from mailbrief.ui.labels import button_label, outline_button, plain_label, wrap_label
from mailbrief.ui.layouts import take_widget
from mailbrief.ui.lists import SafeList, clear_list
from mailbrief.ui.navigation import legacy_page_route, search_route
from mailbrief.ui.palette import CommandPalette
from mailbrief.ui.planning_dialog import PlanningDialog
from mailbrief.ui.preferences import DesktopPreferences
from mailbrief.ui.preferences_view import AUTO_DISCONNECTED, region_zones
from mailbrief.ui.project_page import ProjectPage
from mailbrief.ui.projects_view import ProjectsDialog
from mailbrief.ui.proposals_view import ProposalsDialog
from mailbrief.ui.run_view import ROW_ROLE, ShortlistDelegate, shortlist_row
from mailbrief.ui.scheduler import RefreshScheduler
from mailbrief.ui.scheduling_view import PlanningBackend, SchedulingDialog, focus_demands
from mailbrief.ui.settings_view import SIGN_IN_UNSAVED, SettingsDialog
from mailbrief.ui.task_picker import TaskPickerDialog
from mailbrief.ui.theme import (
    CAPTION_PX,
    SMALL_PX,
    TITLE_PX,
    ColorScheme,
    ThemeMode,
    apply_theme,
    current_mode,
    current_scheme,
    system_mode,
)
from mailbrief.ui.today_view import DayOverview, DayPanel
from mailbrief.ui.upcoming_view import UpcomingDialog
from mailbrief.ui.weak import weak_method
from mailbrief.ui.weekly_review_view import NEXT_WEEK_NOTHING, WeeklyReviewDialog
from mailbrief.ui.workload_text import today_text
from mailbrief.ui.workspace import PAGE_SHORTCUTS as PAGE_SHORTCUTS
from mailbrief.ui.workspace import ThreePaneWorkspace


class DesktopBackend(Protocol):
    async def insights(self) -> InsightsBackend: ...

    def reset_inbox_browsing(self) -> None: ...

    async def sync_inbox(
        self, cancel: asyncio.Event, progress: Callable[[SyncProgress], None]
    ) -> SyncResult: ...
    async def inbox_messages(
        self, account_email: str, offset: int = 0, *, query: str = "", cached_page: bool = False
    ) -> InboxPage: ...

    async def browse_inbox(
        self,
        account_email: str,
        cancel: asyncio.Event,
        *,
        load_more: bool = False,
        query: str = "",
    ) -> InboxPage: ...
    async def current_search_hit(self, hit: SearchHit) -> bool: ...

    async def search(
        self, text: str, account_email: str | None, *, related: bool = False
    ) -> SearchResults: ...
    async def inbox_position(self, account_email: str, provider_message_id: str) -> int | None: ...
    async def set_wanted(
        self, account_email: str, provider_message_id: str, wanted: bool
    ) -> None: ...
    async def cached_accounts(self) -> tuple[CachedAccount, ...]: ...
    async def cached_messages(
        self, account_id: int, day: date, offset: int = 0
    ) -> CachedMailPage: ...
    async def get_preferences(self) -> DesktopPreferences: ...
    async def save_preferences(self, preferences: DesktopPreferences) -> None: ...
    async def get_owner_preferences(self) -> OwnerPreferences: ...
    async def save_owner_preferences(
        self, edit: PreferencesEdit, revision: int
    ) -> OwnerPreferences: ...
    async def reset_owner_preferences(self) -> OwnerPreferences: ...
    async def local_ai_status(self) -> SetupStatus: ...
    async def setup_local_ai(self, progress: Callable[[SetupProgress], None]) -> SetupStatus: ...
    async def remove_local_ai(self) -> None: ...
    async def save_key(self, key: SecretStr) -> None: ...
    async def remove_key(self) -> None: ...
    async def revoke_consent(self) -> int: ...
    async def load_saved(self) -> DailyDigest | None: ...
    async def connect(self, *, silent_only: bool) -> str: ...
    async def ai_status(self) -> str: ...
    async def disconnect(self) -> None: ...
    async def generate(
        self,
        gate: ConsentGate,
        review: ShortlistGate,
        cancel: asyncio.Event,
        progress: Callable[[SyncProgress], None],
        local_date: date | None = None,
    ) -> BriefRunResult: ...
    async def generate_automatic(
        self, cancel: asyncio.Event, progress: Callable[[SyncProgress], None]
    ) -> BriefRunResult: ...
    async def auto_send_status(self, account_email: str | None) -> AutoSendStatus | None: ...
    async def set_auto_send(
        self, limit: int, account_email: str | None
    ) -> AutoSendStatus | None: ...
    async def list_briefs(self) -> tuple[SavedBriefSummary, ...]: ...
    async def load_brief(self, account_email: str, local_date: date) -> DailyDigest | None: ...
    async def missed_days(self, account_email: str) -> tuple[date, ...]: ...
    async def close(self) -> None: ...
    async def list_actions(self, view: ActionFilter) -> tuple[Action, ...]: ...

    async def get_action(self, public_id: str) -> Action: ...

    async def task_evidence(self, public_id: str, account_email: str | None) -> TaskEvidence: ...
    async def capture(self, request: CaptureRequest) -> Action | Draft: ...
    async def day_plans(self, first: date, last: date) -> tuple[DayPlan, ...]: ...
    async def focus_candidates(self, day: date, text: str = "") -> tuple[Action, ...]: ...
    async def capture_inbox(self) -> tuple[Action | Draft, ...]: ...
    async def keep_capture(self, record: Action | Draft) -> Action | Draft: ...
    async def preview_plan_transfer(
        self, source: date, destination: date, move: bool
    ) -> PlanTransfer: ...
    async def apply_plan_transfer(self, preview: PlanTransfer, zone: ZoneInfo) -> DayPlan: ...
    async def select_day_task(
        self, day: date, zone: ZoneInfo, task_id: str, revision: int
    ) -> DayPlan: ...
    async def deselect_day_task(self, day: date, item_id: str, revision: int) -> DayPlan: ...
    async def reorder_day_tasks(
        self, day: date, item_ids: tuple[str, ...], revision: int
    ) -> DayPlan: ...
    async def accept_suggestion(self, suggestion_id: int) -> Action: ...
    async def brief_links(self, digest: DailyDigest) -> dict[str, tuple[ThreadLink, ...]]: ...
    async def brief_proposals(
        self, digest: DailyDigest
    ) -> dict[str, tuple[ActionProposal, ...]]: ...
    async def apply_proposal(self, proposal_id: int, revision: int) -> Action: ...
    async def undo_apply_proposal(self, proposal_id: int, revision: int) -> Action: ...
    async def dismiss_proposal(self, proposal_id: int) -> None: ...
    async def restore_proposal(self, proposal_id: int) -> None: ...
    async def accept_into(
        self, suggestion_id: int, public_id: str, revision: int
    ) -> AcceptedInto: ...
    async def undo_accept_into(
        self,
        suggestion_id: int,
        public_id: str,
        revision: int,
        remove_source: bool,
        *,
        previous: DecisionSnapshot,
    ) -> Action: ...
    async def mark_thread_seen(self, public_id: str, revision: int) -> Action: ...
    async def dismiss_suggestion(self, suggestion_id: int) -> None: ...
    async def restore_suggestion(self, suggestion_id: int) -> None: ...
    async def unaccept_action(self, public_id: str, revision: int) -> None: ...
    async def list_projects(self) -> tuple[Project, ...]: ...
    async def list_areas(self) -> tuple[LifeArea, ...]: ...
    async def list_organization(
        self,
    ) -> tuple[tuple[Project, ...], tuple[LifeArea, ...], tuple[str, ...], tuple[str, ...]]: ...
    async def save_organization(
        self, kind: str, public_id: str | None, revision: int | None, edit: AreaEdit
    ) -> Project | LifeArea: ...
    async def archive_project(self, public_id: str, revision: int, archived: bool) -> Project: ...
    async def delete_area(self, public_id: str, revision: int) -> None: ...
    async def list_grouped_actions(
        self, view: ActionFilter, group: str, group_id: str | None
    ) -> tuple[Action, ...]: ...
    async def count_grouped_actions(
        self, view: ActionFilter, group: str, group_id: str | None
    ) -> int: ...
    async def create_action(
        self,
        edit: ActionEdit,
        steps: Sequence[StepEdit],
        repeat: RepeatRule | None = None,
        deadline: DeadlineChange | None = None,
        *,
        command_id: str | None = None,
    ) -> Action: ...
    async def undo_action_status(self, public_id: str, revision: int) -> Action: ...
    async def save_action(
        self,
        public_id: str,
        revision: int,
        edit: ActionEdit,
        steps: Sequence[StepEdit] | None = None,
        repeat: RepeatEdit | None = None,
        deadline: DeadlineChange | None = None,
    ) -> Action: ...
    async def set_step_done(
        self, public_id: str, revision: int, step_id: int, done: bool
    ) -> Action: ...
    async def add_step(self, public_id: str, revision: int, text: str) -> Action: ...
    async def complete_action(self, public_id: str, revision: int) -> Action: ...
    async def skip_action(self, public_id: str, revision: int) -> Action: ...
    async def reopen_action(self, public_id: str, revision: int) -> Action: ...
    async def delete_action(self, public_id: str, revision: int) -> None: ...
    async def restore_action(self, public_id: str) -> Action: ...
    async def count_actions(self, view: ActionFilter) -> int: ...
    async def list_drafts(self) -> tuple[DraftSummary, ...]: ...
    async def get_draft(self, public_id: str) -> Draft: ...
    async def create_draft(
        self, kind: DraftKind, project_public_id: str | None = None
    ) -> Draft: ...
    async def set_note_project(
        self, public_id: str, revision: int, project_public_id: str | None
    ) -> Draft: ...
    async def set_note_task(
        self, public_id: str, revision: int, action_public_id: str | None
    ) -> Draft: ...
    async def task_choices(self, text: str = "") -> tuple[TaskChoice, ...]: ...
    async def create_reply_draft(self, account_email: str, provider_message_id: str) -> Draft: ...
    async def create_draft_for_action(self, public_id: str, kind: DraftKind) -> Draft: ...
    async def autosave_draft(self, public_id: str, revision: int, edit: DraftEdit) -> Draft: ...
    async def checkpoint_draft(self, public_id: str, revision: int) -> DraftVersionInfo | None: ...
    async def draft_versions(self, public_id: str) -> tuple[DraftVersionInfo, ...]: ...
    async def draft_version(self, public_id: str, number: int) -> DraftVersion: ...
    async def restore_draft_version(self, public_id: str, revision: int, number: int) -> Draft: ...
    async def save_draft_as_new(self, public_id: str, edit: DraftEdit) -> Draft: ...
    async def delete_draft(self, public_id: str, revision: int) -> None: ...
    async def restore_draft(self, public_id: str) -> Draft: ...
    async def drafting_ready(self) -> bool: ...
    async def available_drafting_parts(self, public_id: str) -> frozenset[DraftContextPart]: ...
    async def prepare_drafting(self, public_id: str, options: DraftingOptions) -> DraftingPlan: ...
    async def generate_draft(
        self, plan: DraftingPlan, gate: DraftingGate, cancel: asyncio.Event
    ) -> DraftingOutcome: ...

    # The calendar (ADR 0018): local data only.
    async def calendar_range(
        self, first_day: date, last_day: date, zone: ZoneInfo
    ) -> CalendarRange: ...
    async def today_summary(self, day: date, zone: ZoneInfo, now: datetime) -> DaySummary: ...
    async def weekly_review(self, week: date, zone: ZoneInfo) -> WeeklyReview: ...
    async def mark_week_reviewed(
        self, week: date, revision: int | None, reviewed: bool
    ) -> WeeklyReviewRecord: ...
    async def attach_week_reflection(
        self, week: date, revision: int | None, note_public_id: str
    ) -> WeeklyReviewRecord: ...
    async def create_event(self, edit: EventEdit) -> CalendarEvent: ...
    async def save_event(self, public_id: str, revision: int, edit: EventEdit) -> CalendarEvent: ...
    async def delete_event(self, public_id: str, revision: int) -> None: ...
    async def restore_event(self, public_id: str) -> CalendarEvent: ...
    # Work blocks (ADR 0028): time set aside for a task, which never changes the task.
    async def open_task_choices(self, text: str = "") -> tuple[TaskChoice, ...]: ...
    async def schedule_block(self, action_public_id: str, time: BlockTime) -> BlockSaved: ...
    async def move_block(self, public_id: str, revision: int, time: BlockTime) -> BlockSaved: ...
    async def undo_block_move(
        self, public_id: str, revision: int, previous: BlockTime
    ) -> BlockSaved: ...
    async def unschedule_block(self, public_id: str, revision: int) -> WorkBlock: ...
    async def restore_block(self, public_id: str) -> BlockSaved: ...
    async def lock_block(self, public_id: str, revision: int, locked: bool) -> BlockSaved: ...
    # Working hours and the tasks to schedule (ADR 0029): local only.
    async def working_hours(self) -> WorkingHours: ...
    async def save_working_hours(self, edit: HoursEdit, revision: int) -> WorkingHours: ...
    async def next_free(
        self, after: datetime, length_minutes: int, zone: ZoneInfo
    ) -> datetime | None: ...
    async def unscheduled_tasks(self, today: date, zone: ZoneInfo) -> UnscheduledTasks: ...
    # Google Calendar, read-only, over the one Google sign-in (ADR 0019).
    async def calendar_allowed(self) -> bool | None: ...
    async def allow_calendar(self) -> bool: ...
    async def sync_calendar(self, around: date, zone: ZoneInfo) -> CalendarSyncResult: ...
    # Plan with AI (ADR 0018, phase 3b).
    async def prepare_planning(
        self, options: PlanningOptions, first_day: date, zone: ZoneInfo
    ) -> PreparedPlan: ...
    async def generate_planning(
        self, plan: PreparedPlan, gate: PlanningGate, cancel: asyncio.Event
    ) -> PlanningOutcome: ...
    async def apply_calendar_changes(self, changes: Sequence[EventChange]) -> AppliedBatch: ...
    async def undo_calendar_changes(self, batch: AppliedBatch) -> None: ...
    async def prepare_breakdown(
        self, public_id: str, options: BreakdownOptions
    ) -> BreakdownPlan: ...
    async def run_breakdown(
        self, plan: BreakdownPlan, gate: BreakdownGate, cancel: asyncio.Event
    ) -> BreakdownOutcome: ...
    async def close_breakdown(
        self, plan: BreakdownPlan, ending: BreakdownEnding, error_code: str | None = None
    ) -> None: ...
    async def apply_breakdown(
        self, proposal: BreakdownProposal, kept: Sequence[KeptStep]
    ) -> BreakdownApplied: ...
    async def dismiss_breakdown(self, generation_id: str) -> None: ...
    async def undo_breakdown(self, generation_id: str, revision: int) -> Action: ...
    async def owner_consents(self) -> tuple[str, ...]: ...


class _Gone(Enum):
    """What MainWindow._unless_stale returns when the change didn't happen."""

    GONE = auto()


_GONE: Final = _Gone.GONE


# Raised when the brief, an action or a draft changed since it was shown; the window reloads.
_STALE = (
    ActionConflictError,
    ActionNotFoundError,
    SuggestionNotFoundError,
    ProposalNotFoundError,
    DraftConflictError,
    DraftNotFoundError,
    EventConflictError,
    EventNotFoundError,
    BlockConflictError,
    BlockNotFoundError,
    BreakdownConflictError,
    BreakdownNotFoundError,
)
# Raised when the open draft changed elsewhere; the editor keeps the text.
_DRAFT_STALE = (DraftConflictError, DraftNotFoundError)
_PICK_ONE = "Select at least one message to analyze, or Cancel."
_NOT_REFRESHED = "The view could not be refreshed; restart Forewit to see the latest."
_BUSY = "Forewit is busy; try again in a moment."
_CANCELLED = "Cancelled. The displayed saved brief is unchanged."
_BRIEFS_UNAVAILABLE = "Saved briefs open once local storage loads. Choose Retry loading saved data."
_EDITOR_STALE = (
    "This action changed since you opened it. Your edits are still here — copy what you "
    "need, then Cancel and reopen the action."
)
_EDITOR_FAILED = "Couldn't save. Your edits are still here; try again."
_CALENDAR_NOT_CONNECTED = "Connect Gmail to see your Google Calendar here."
_CALENDAR_ASK = "Google Calendar isn't allowed yet. Choose Allow Google Calendar."
_CALENDAR_ALLOWING = "Allow Google Calendar in your browser."
_CALENDAR_NOT_GRANTED = (
    "Google didn't grant calendar access. Choose Allow Google Calendar and tick both calendar "
    "boxes."
)
_CALENDAR_ALLOW_STOPPED = (
    "Google Calendar wasn't allowed; Gmail is still connected. Choose Allow Google Calendar "
    "and pick your Gmail account."
)
_CALENDAR_BUSY = "Google Calendar is busy; try again in a minute."
_CALENDAR_CANCELLED = "Cancelled. The Calendar page shows what was saved."
_CALENDAR_ALLOW_CANCELLED = (
    "Cancelled. Gmail is still connected; choose Allow Google Calendar to try again."
)
_CALENDAR_UNREACHABLE = "Couldn't reach Google Calendar; the Calendar page shows what was saved."
_CALENDAR_STOPPED = {
    "AUTH_REQUIRED": "Google Calendar stopped: connect Gmail again.",
    "PERMISSION_DENIED": "Google Calendar stopped: access was denied.",
    "RATE_LIMITED": "Google Calendar stopped: it is busy; try again in a minute.",
}
_EVENT_STALE = (
    "This event changed since you opened it. Your edits are still here — copy what you "
    "need, then Cancel and reopen the event."
)
_BLOCK_STALE = "This scheduled time changed since you opened it; Cancel and open it again."
_BLOCK_DONE = "This task is done, so its time stays put. Reopen the task to move it."
_TASK_UNREADABLE = "That task couldn't be loaded. Try again."
_HOURS_UNREADABLE = "Your working hours couldn't be loaded. Try again."
_NO_FREE_TIME = "No free stretch that long in the next two weeks; choose a time."
_NO_SOURCE = "That email is no longer in local mail."
_DRAFT_CLOSE_FAILED = "Couldn't save. Your text is still here; try again."
_DRAFT_EXPORT_FAILED = "Couldn't export. Check the folder and try again."
_AI_CANCELLED = "Cancelled. Your text is unchanged."
_AI_DECLINED = "Nothing was sent: AI drafting needs your consent first."
_AI_FAILED = "Couldn't write with Groq. Your text is unchanged."
_REFRESH_DISCONNECTED = "Automatic refresh skipped: connect Gmail first."
_REFRESH_FAILED = "Refresh failed. The displayed saved brief is unchanged."
_AUTOMATIC = "Automatic refresh: "


def calendar_sync_text(result: CalendarSyncResult) -> str:
    """What a Google Calendar sync did, in one sentence of fixed words and counts."""
    if result.stopped_code is not None:
        return _CALENDAR_STOPPED.get(result.stopped_code, _CALENDAR_UNREACHABLE)
    if result.failed:
        return (
            f"Google Calendar updated {result.synced} of {result.calendars} calendars; "
            "the others show what was saved."
        )
    events = "1 event" if result.events == 1 else f"{result.events} events"
    calendars = "1 calendar" if result.calendars == 1 else f"{result.calendars} calendars"
    return f"Google Calendar updated: {events} from {calendars}."


def _review_hint(limit: int) -> str:
    noun = "message" if limit == 1 else "messages"
    return (
        "Review today's Inbox. Suggested messages are checked; add or remove any message, "
        f"up to {limit} {noun}. Only checked messages will have their bodies retrieved."
    )


def _too_many(limit: int) -> str:
    return f"Choose at most {limit} {'message' if limit == 1 else 'messages'} before continuing."


_EXCLUDED_TIP = (
    "This sender is excluded in Settings > Preferences, so this message is never analyzed. "
    "Change the rule there to include it."
)


def thread_check_text(sync: SyncResult) -> str:
    """The run's check of tracked threads in one sentence, never with its code; empty when
    no threads were tracked."""
    if sync.threads_stopped_code:
        return "Thread checks stopped early."
    tracked, checked = sync.threads_tracked, sync.threads_checked
    if not tracked:
        return ""
    noun = "thread" if tracked == 1 else "threads"
    if checked == tracked:
        return f"Checked {checked} tracked {noun}."
    return f"Checked {checked} of {tracked} tracked {noun}; {sync.threads_failed} failed."


def _count_messages(count: int, *, new: bool = False) -> str:
    noun = "new message" if new else "message"
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _ready_text(ready: int) -> str:
    """How many new messages an automatic run found ready to review (ADR 0017)."""
    if ready == 0:
        return "Nothing new to review."
    if ready == 1:
        return "1 new message is ready to review."
    return f"{ready} new messages are ready to review."


_RUN_WIDTH = 760
# Ctrl+1 to Ctrl+7 (Cmd on macOS) show the sidebar's pages, in its order.
# Ctrl+1 to Ctrl+7 follow the sidebar's order.


def _step_heading(layout: QVBoxLayout, step: str, title: str) -> tuple[QLabel, QLabel]:
    """A run step's caption ("Step 1 of 2") above its title."""
    caption = plain_label(step, tone="muted", px=CAPTION_PX)
    caption.setObjectName("stepCaption")
    layout.addWidget(caption)
    heading = plain_label(title, px=TITLE_PX, semibold=True)
    heading.setObjectName("stepTitle")
    layout.addWidget(heading)
    return caption, heading


def _page(widget: QWidget, name: str, accessible_name: str, *, margins: int = 12) -> QWidget:
    """A workspace page holding ``widget``, with ``margins`` px around it."""
    page = QWidget()
    page.setObjectName(name)
    page.setAccessibleName(accessible_name)
    layout = QVBoxLayout(page)
    layout.setContentsMargins(margins, margins, margins, margins)
    layout.addWidget(widget)
    return page


class _ApprovedGate:
    """The editor's preview already asked; first use also needs the ticked consent box."""

    def __init__(self, agreed: bool) -> None:
        self._agreed = agreed

    async def request_drafting_consent(self, preview: DraftingPreview) -> bool:
        return self._agreed or not preview.first_use


class _ApprovedPreview:
    """The gate of Plan with AI and of Break down with AI: the dialog's preview already
    asked; first use also needs the ticked consent box."""

    def __init__(self, agreed: bool) -> None:
        self._agreed = agreed

    async def request_planning_consent(self, preview: PlanningPreview) -> bool:
        return self._agreed or not preview.first_use

    async def request_breakdown_consent(self, preview: BreakdownPreview) -> bool:
        return self._agreed or not preview.first_use


def _answer_problems(what: str) -> dict[str, str]:
    """What an unusable answer means, by its code, for a request that left ``what`` as it was."""
    unchanged = f"Your {what} is unchanged"
    return {
        "AI_OUTPUT_INCOMPLETE": f"Groq's answer was cut off. {unchanged}; try again.",
        "AI_INVALID_OUTPUT": f"Groq's answer couldn't be used. {unchanged}; try again.",
        "AI_REFUSED": f"Groq declined this request. {unchanged}.",
    }


_PLAN_PROBLEMS: Final = _answer_problems("calendar")
_PLAN_FAILED: Final = "Planning with AI failed. Your calendar is unchanged; try again."
_PLAN_DECLINED: Final = "Nothing was sent. Your calendar is unchanged."
_PLAN_CANCELLED: Final = "Cancelled. Nothing was changed."
_PLAN_SIGN_IN: Final = (
    "Google rejected the sign-in. Connect Gmail again, or untick Google Calendar times."
)
_PLAN_STALE: Final = (
    "Your calendar changed since you asked, so nothing was applied. Discard and ask again."
)


def planning_problem_text(code: str | None) -> str:
    """What a failed request means, in the calendar's words; other codes keep their own."""
    return _PLAN_PROBLEMS.get(code or "") or error_guidance(code or "AI_PROVIDER_ERROR")


_BREAKDOWN_PROBLEMS: Final = _answer_problems("task")
_BREAKDOWN_FAILED: Final = "Breaking down with AI failed. Your task is unchanged; try again."
_BREAKDOWN_DECLINED: Final = "Nothing was sent. Your task is unchanged."
_BREAKDOWN_CANCELLED: Final = "Cancelled. Your task is unchanged."
_BREAKDOWN_NO_STEPS: Final = "Groq proposed no new steps for this task. Your task is unchanged."
_BREAKDOWN_UNEXPECTED: Final = "BREAKDOWN_UNEXPECTED_ERROR"  # The history's code; no text.


def breakdown_problem_text(code: str | None) -> str:
    """What a failed breakdown means, in the task's words; other codes keep their own."""
    return _BREAKDOWN_PROBLEMS.get(code or "") or error_guidance(code or "AI_PROVIDER_ERROR")


class DraftWrites:
    """One serialized, coalescing queue for the open draft's writes.

    The owner's typing never makes the window busy, so draft writes do not go through
    MainWindow.start(). Autosaves coalesce: only the newest waiting snapshot is saved, and
    it is read when its turn comes. Every other operation waits for waiting snapshots
    first. drain() waits for everything queued, so shutdown can finish it before the
    database is closed. Operations handle their own failures; anything left is logged.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._snapshot: Callable[[], Awaitable[object]] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def idle(self) -> bool:
        return all(task.done() for task in self._tasks)

    def autosave(self, save: Callable[[], Awaitable[object]]) -> None:
        """Queue a save; it replaces any save still waiting."""
        self._snapshot = save
        self._spawn(self._flush())

    def run(self, operation: Callable[[], Awaitable[object]]) -> None:
        """Queue an operation to run once every earlier write, and any waiting save, is done."""
        self._spawn(self._then(operation))

    async def drain(self) -> None:
        # Finished tasks leave the set only once the loop runs their callbacks, and gather()
        # returns without yielding when every task is done, so wait only for unfinished ones.
        while pending := [task for task in self._tasks if not task.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    def _spawn(self, work: Coroutine[object, object, None]) -> None:
        try:
            task = asyncio.get_running_loop().create_task(work)
        except RuntimeError as exc:
            # Only possible once the event loop has stopped, when nothing can be saved.
            work.close()
            log_failure(exc)
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _save_waiting(self) -> None:
        save, self._snapshot = self._snapshot, None
        if save is not None:
            await save()

    async def _flush(self) -> None:
        async with self._lock:
            await self._guard(self._save_waiting)

    async def _then(self, operation: Callable[[], Awaitable[object]]) -> None:
        async with self._lock:
            await self._guard(self._save_waiting)
            await self._guard(operation)

    @staticmethod
    async def _guard(operation: Callable[[], Awaitable[object]]) -> None:
        try:
            await operation()
        except Exception as exc:
            log_failure(exc)


def block_status(verb: str, title: str, saved: BlockSaved) -> str:
    """ "Scheduled: Draft report.", with what it overlaps and whether it ends after the
    task's deadline: warnings only, since a block never stops a save (ADR 0028)."""
    text = f"{verb}: {title}."
    if saved.overlaps:
        more = f" and {saved.more_overlaps} more" if saved.more_overlaps else ""
        text += f" Overlaps {', '.join(saved.overlaps)}{more}."
    if saved.after_deadline:
        text += " Ends after the task's deadline."
    if saved.outside_hours:
        text += " Outside your working hours."
    if saved.buffered:
        text += f" Within the buffer of {', '.join(saved.buffered)}."
    return text


class MainWindow(QMainWindow):
    """Keep the last saved brief visible throughout refresh, failure and cancellation."""

    closing = Signal()

    def __init__(
        self,
        backend: DesktopBackend,
        *,
        database_path: Path | None = None,
        appearance: AppearanceStore | None = None,
        saved_appearance: Appearance | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self._navigation_generation = 0
        self._search_account: str | None = None
        self._history_preview_read = 0
        self._capture_task: asyncio.Task[None] | None = None
        self._focus_task: asyncio.Task[None] | None = None
        self._focus_search_read = 0
        self.capture_dialog = CaptureDialog(self)
        self.capture_dialog.save_requested.connect(self._request_capture_save)
        self.capture_dialog.open_requested.connect(self._open_captured)
        self.capture_dialog.today_requested.connect(self._add_captured_today)
        # Without a store (in tests), an appearance change applies but isn't saved.
        self.appearance_writes = (
            None if appearance is None else AppearanceWriter(appearance, self._appearance_not_saved)
        )
        # The colour scheme and glass choices in effect, saved whole on every change: as
        # startup already read them, or read here.
        if saved_appearance is not None:
            self.appearance = saved_appearance
        else:
            self.appearance = Appearance() if appearance is None else appearance.load()
        self.pending_restore: tuple[Path, BackupMetadata] | None = None
        self._unsaved_drafts: set[str] = set()
        self.data_dialog = (
            None
            if database_path is None
            else DataDialog(
                self,
                database_path,
                weak_method(self._run_data),
                weak_method(self._request_restore),
                weak_method(self._refresh_data),
            )
        )
        self.task: asyncio.Task[None] | None = None
        self._local_run: asyncio.Task[None] | None = None
        self._local_cancel = asyncio.Event()
        self._email_analysis_mode = AnalysisMode.CLOUD
        self._pending_brief: DailyDigest | None = None
        self._cancel = asyncio.Event()
        self._review: asyncio.Future[tuple[str, ...] | None] | None = None
        # The review in progress: its message limit and the messages it can't select.
        self._review_limit = MAX_SHORTLIST_SIZE
        self._review_blocked: frozenset[str] = frozenset()
        self._consent: asyncio.Future[bool] | None = None
        self._ready = False
        self._closing = False
        self._shutdown_complete = False
        self._cancellable = True
        # The one change that Undo reverses: its button label and the operation that undoes it.
        self._undo: tuple[str, Callable[[], Awaitable[None]]] | None = None
        # The connected Gmail account, known once a connection succeeds.
        self._account_email: str | None = None
        # The brief shown: None for the latest, else a past brief's account and date.
        self._shown: tuple[str, date] | None = None
        # Whether the running operation is an automatic refresh (ADR 0017): its failures are
        # reported as such, and it never opens a panel or dialog.
        self._automatic_active = False
        # When the running sync finished, once its review opens: the review and consent may
        # follow it by many minutes. The header shows the last such time, ``_checked``, with
        # its date once it isn't today; ``_day`` is the owner's day the views were built
        # for, then at each minute tick.
        self._synced_at: datetime | None = None
        self._checked: datetime | None = None
        self._day: date | None = None
        # A new day's reload of the actions and Briefs, waiting for the window to be free.
        self._day_refresh_pending = False
        # Carryover and overdue labels use the owner's local day.
        self.now: Callable[[], datetime] = utc_now
        self.zone = resolve_timezone(None)
        set_owner_zone(self.zone)
        self._system_zone = False  # No zone saved: the owner's zone follows the system's.
        if self.data_dialog is not None:
            self.data_dialog.today = weak_method(self._local_today)
        self._projects: tuple[Project, ...] = ()
        self._task_choice_read = 0  # The newest Link to task search; older answers are dropped.
        self._areas: tuple[LifeArea, ...] = ()
        self.projects_dialog = ProjectsDialog(self)
        self.projects_dialog.save_requested.connect(self._request_save_organization)
        self.projects_dialog.archive_requested.connect(self._request_archive_project)
        self.projects_dialog.delete_area_requested.connect(self._request_delete_area)
        self.action_editor = ActionEditor(self)
        self.action_editor.finished.connect(self._action_editor_finished)
        self.action_editor.save_requested.connect(self._request_save_action)
        self.event_editor = EventEditor(self)
        self.google_event_dialog = GoogleEventDialog(self)
        self.google_event_dialog.source_requested.connect(self._open_calendar_link)
        self.google_event_dialog.event_requested.connect(self._request_event)
        self.event_editor.save_requested.connect(self._request_save_event)
        self.planning_dialog = PlanningDialog(self)
        # Break down with AI (ADR 0033): the prepared plan until it is asked, the proposal
        # until it is applied or turned down, and the request in progress.
        self.breakdown_dialog = BreakdownDialog(self)
        self.breakdown_dialog.preview_requested.connect(self._request_breakdown_preview)
        self.breakdown_dialog.ask_requested.connect(self._request_breakdown_ask)
        self.breakdown_dialog.apply_requested.connect(self._request_apply_breakdown)
        self.breakdown_dialog.cancel_requested.connect(self._cancel_breakdown)
        self.breakdown_dialog.finished.connect(self._breakdown_finished)
        self._breakdown_task_id: str | None = None
        self._breakdown_plan: BreakdownPlan | None = None
        self._breakdown_proposal: BreakdownProposal | None = None
        self._breakdown_request = 0  # Each opening; a stale prepare is dropped.
        self._breakdown_cancel: asyncio.Event | None = None
        self._breakdown_run: asyncio.Task[BreakdownOutcome] | None = None
        self._ai_ready = False  # A Groq key and model are saved.
        # Work blocks (ADR 0028): choose a task, then its time; or open a block.
        self.block_editor = BlockEditor(self)
        self.scheduling_dialog = SchedulingDialog(self, cast(PlanningBackend, backend))
        self.scheduling_dialog.changed.connect(self._scheduling_changed)
        self.hours_editor = HoursEditor(self)
        self.hours_editor.save_requested.connect(self._request_save_hours)
        self.block_editor.save_requested.connect(self._request_save_block)
        self.block_editor.lock_requested.connect(self._request_block_lock)
        self.block_editor.unschedule_requested.connect(self._request_unschedule_from_editor)
        self.block_editor.task_requested.connect(
            lambda public_id: self._navigate(TaskRoute(public_id=public_id))
        )
        self.block_picker = TaskPickerDialog(
            self,
            title="Schedule a task",
            blurb="Choose the task to set aside time for. The task stays as it is.",
            action="Choose",
            name="Choose a task to schedule",
        )
        self.block_picker.setObjectName("blockTaskPicker")
        self.block_picker.search_requested.connect(self._search_block_tasks)
        self.block_picker.chosen.connect(
            lambda public_id: self._open_new_block(public_id, self._block_day)
        )
        self._block_day: date | None = None  # The day Schedule task was asked on.
        self._block_open_read = 0  # The newest task read for new time; older ones are dropped.
        # The latest block move offered for Undo: its block, its revision after the move and
        # its time before the first of the moves in a row, so nudges undo together.
        self._block_move: tuple[str, int, BlockTime] | None = None
        for drawer in (
            self.event_editor,
            self.google_event_dialog,
            self.planning_dialog,
            self.block_editor,
            self.hours_editor,
        ):
            drawer.setProperty("presentation", "drawer")
        self.planning_dialog.preview_requested.connect(self._request_planning_preview)
        self.planning_dialog.ask_requested.connect(self._request_planning_ask)
        self.planning_dialog.apply_requested.connect(self._request_apply_planning)
        self.planning_dialog.cancel_requested.connect(self._cancel_planning)
        self._planning_plan: PreparedPlan | None = None
        self._planning_request = 0  # Each opening of Plan with AI; a stale prepare is dropped.
        self._planning_cancel: asyncio.Event | None = None
        self._planning_task: asyncio.Task[PlanningOutcome] | None = None
        self._calendar_week: date | None = None  # The Monday shown; None follows today.
        self._calendar_day: date | None = None  # The Day view's day; None follows today.
        # The 1st of the month the Month view shows; None follows today.
        self._calendar_month: date | None = None
        self._calendar_allowed: bool | None = None  # The sign-in allows Calendar; None: unknown.
        self._calendar_shown: CalendarRange | None = None
        # Reads run beside start()'s operations, since they change nothing: the week shown,
        # a search, and Settings opening while an operation runs. The newest read of the
        # week wins, and shutdown waits for them all before closing the database.
        self._calendar_reads: set[asyncio.Task[None]] = set()
        self._settings_opening: asyncio.Task[None] | None = None  # Until Settings shows.
        self._draft_reads: set[asyncio.Task[None]] = set()
        self._calendar_read = 0
        self._day_read = 0  # Like the calendar's: the newest read of "Your day" wins.

        self.action_editor.create_requested.connect(self._request_create_action)
        self.draft_writes = DraftWrites()
        # The generation in progress: its plan, its cancel flag and its task.
        self._drafting_plan: DraftingPlan | None = None
        self._drafting_cancel: asyncio.Event | None = None
        self._drafting_task: asyncio.Task[DraftingOutcome] | None = None
        self.draft_editor = DraftEditor(self)
        self._connect_draft_editor(self.draft_editor)
        self.cached_dialog = CachedMailDialog(self)
        self.cached_dialog.setProperty("presentation", "center")
        self.proposals_dialog = ProposalsDialog(self)
        self.evidence_dialog = EvidenceDialog(self)
        self.proposals_dialog.apply_requested.connect(self._request_apply_from_dialog)
        self.proposals_dialog.dismiss_requested.connect(
            lambda proposal_id: self._start_from_link(lambda: self._dismiss_proposal(proposal_id))
        )
        self.history_panel = BriefHistoryPanel()
        self.history_panel.open_requested.connect(self._request_open_brief)
        self.history_panel.generate_requested.connect(self._request_brief_day)
        self.history_panel.preview_requested.connect(self._request_history_preview)
        self.cached_dialog.page_requested.connect(self._request_cached_page)
        self.settings_dialog = SettingsDialog(self)
        self.auto_send_dialog = AutoSendDialog(self.settings_dialog)
        self.auto_send_dialog.save_requested.connect(self._request_set_auto_send)
        # When an automatic run is due, by the owner's schedule; it stops with the window.
        self.scheduler = RefreshScheduler(self, clock=weak_method(self._now))
        self.scheduler.due.connect(self._refresh_due)
        # Once a minute, so a new day dates the check time and recounts the deadline chips.
        self.day_timer = QTimer(self)
        self.day_timer.setInterval(60_000)
        self.day_timer.timeout.connect(self._minute_tick)
        self.day_timer.start()
        self.settings_dialog.save_requested.connect(self._request_save_preferences)
        self.settings_dialog.key_requested.connect(self._request_save_key)
        self.settings_dialog.remove_key_requested.connect(
            lambda: self.start(self._remove_key, cancellable=False)
        )
        self.settings_dialog.revoke_requested.connect(self._request_revoke_consent)
        self.settings_dialog.stop_requested.connect(self.cancel)
        appearance_panel = self.settings_dialog.appearance_panel
        appearance_panel.scheme_chosen.connect(self._change_scheme)
        appearance_panel.mode_chosen.connect(self._change_mode)
        application = QApplication.instance()
        if isinstance(application, QApplication):
            # A slot of the window: Qt drops the connection when it is destroyed.
            application.styleHints().colorSchemeChanged.connect(self._system_mode_changed)
        appearance_panel.transparency_chosen.connect(self._change_transparency)
        appearance_panel.motion_chosen.connect(self._change_motion)
        # How glass is drawn: the system's accessibility settings and the owner's choices.
        self.glass_accessibility = GlassAccessibility(
            self, transparency=self.appearance.transparency, motion=self.appearance.motion
        )
        self.glass_accessibility.changed.connect(appearance_panel.set_system)
        appearance_panel.set_system(self.glass_accessibility.system)
        preferences_panel = self.settings_dialog.preferences_panel
        preferences_panel.local_setup_requested.connect(
            lambda: self.start(self._open_local_setup, cancellable=True)
        )
        preferences_panel.local_remove_requested.connect(
            lambda: self.start(self._remove_local_ai, cancellable=False)
        )
        preferences_panel.save_requested.connect(self._request_save_owner_preferences)
        preferences_panel.reset_requested.connect(
            lambda: self.start(self._reset_owner_preferences, cancellable=False)
        )
        preferences_panel.auto_send_requested.connect(
            lambda: self.start(self._open_auto_send, cancellable=False)
        )
        self.setWindowTitle(DISPLAY_NAME)
        self.resize(1100, 720)
        workspace = self.workspace = ThreePaneWorkspace()
        sidebar = workspace.sidebar
        # The header: when Gmail was last checked, then Sync and review and Cancel.
        self.generate_button = outline_button(
            "&Sync and review",
            "generateButton",
            mnemonic=True,
            primary=True,
            icon_name="refresh",
        )
        self.generate_button.setToolTip("Refresh today's Inbox or retry an incomplete run.")
        self.cancel_button = outline_button("&Cancel", "cancelButton", mnemonic=True)
        workspace.add_header_action("today", self.generate_button)
        workspace.header.add_widget(self.cancel_button)
        self.capture_button = outline_button("Capture", "globalCapture")
        self.capture_button.setAccessibleName("Capture task or note")
        self.capture_button.setToolTip(
            "Capture a task or note (Ctrl+Shift+N, Cmd+Shift+N on macOS)."
        )
        workspace.header.add_widget(self.capture_button)
        self.capture_button.clicked.connect(self._request_capture)
        self.capture_shortcut = QShortcut(QKeySequence("Ctrl+Shift+N"), self)
        self.capture_shortcut.activated.connect(self._request_capture)
        # The sidebar's rows, under the names the rest of the window uses.
        self.settings_button = sidebar.settings
        self.cached_button = sidebar.saved_mail
        self.data_button = sidebar.data
        self.data_button.clicked.connect(lambda: self.start(self._open_data, cancellable=False))
        # Who is signed in and what the AI may do live in Settings' Account card, with
        # Disconnect; the sidebar offers only Google sign-in, and only while signed out.
        self.connection = self.settings_dialog.gmail_status
        self.ai = self.settings_dialog.ai_status
        self.disconnect_button = self.settings_dialog.disconnect_button
        self.connect_button = outline_button(
            "&Google sign-in",
            "connectButton",
            mnemonic=True,
            accessible_name="Sign in with Google",
        )
        sidebar.footer.addWidget(self.connect_button)
        # Today: the banner for a past brief and the retry row, above the brief.
        self.viewing = QWidget()
        self.viewing.setObjectName("viewingBanner")
        self.viewing.setAccessibleName("Brief shown")
        viewing = QHBoxLayout(self.viewing)
        viewing.setContentsMargins(12, 8, 12, 8)
        viewing.setSpacing(8)
        self.viewing_label = wrap_label("", tone="secondary", px=SMALL_PX)
        self.viewing_label.setObjectName("viewingLabel")
        self.latest_button = outline_button("Back to &latest", "latestButton", mnemonic=True)
        viewing.addWidget(self.viewing_label, 1)
        viewing.addWidget(self.latest_button)
        workspace.today_top.addWidget(self.viewing)
        self.viewing.hide()
        self.retry_button = outline_button(
            "&Retry loading saved data", "retryButton", mnemonic=True
        )
        self.retry_button.clicked.connect(lambda: self.start(self.initialize))
        self.retry_row = QWidget()
        self.retry_row.setObjectName("retryRow")
        self.retry_row.setAccessibleName("Retry loading saved data")
        retry = QHBoxLayout(self.retry_row)
        retry.setContentsMargins(12, 8, 12, 8)
        retry.addWidget(self.retry_button)
        retry.addStretch(1)
        workspace.today_top.addWidget(self.retry_row)
        self.focus_panel = FocusPanel(flush=True)  # Edge to edge at the top of the sheet.
        self.focus_dialog = FocusDialog(self)
        for panel in (self.focus_panel, self.focus_dialog.panel):
            panel.change_requested.connect(self._request_focus_change)
            panel.open_requested.connect(self._open_focus_task)
        self.focus_panel.plan_requested.connect(self._open_focus)
        self.focus_panel.schedule_requested.connect(lambda: self._schedule_focus(False))
        self.focus_dialog.panel.schedule_requested.connect(lambda: self._schedule_focus(True))
        self.focus_panel.agenda_requested.connect(self._open_focus_agenda)
        self.focus_dialog.search_requested.connect(self._search_focus)
        self.focus_dialog.select_requested.connect(self._add_captured_today)
        self._focus_day: date | None = None
        self._focus_plan_read = 0
        self._plan_transfer: PlanTransfer | None = None
        self.focus_dialog.date_requested.connect(self._browse_focus_date)
        self.focus_dialog.today_requested.connect(lambda: self._browse_focus_date(None))
        self.focus_dialog.transfer_requested.connect(self._preview_plan_transfer)
        self.focus_dialog.apply_transfer_requested.connect(self._apply_plan_transfer)
        self.focus_dialog.destination.dateChanged.connect(self._invalidate_plan_transfer)
        workspace.today_top.addWidget(self.focus_panel)
        # The focus preview replaces the older equal-weight mail metric strip.
        if (overview := workspace.findChild(QWidget, "todayOverview")) is not None:
            overview.hide()
        # Existing full day cards remain reachable from the attention summary.
        self.day_panel = DayPanel()
        self.day_panel.action_requested.connect(self._open_day_action)
        self.day_panel.event_requested.connect(self._open_day_event)
        self.day_area = DayOverview(self.day_panel, workspace.brief_list)
        workspace.today_top.addWidget(self.day_area)
        self.day_area.hide()
        self.day_toggle = outline_button("Your day", "dayOverviewToggle")
        self.day_toggle.setCheckable(True)
        self.day_toggle.toggled.connect(self.day_area.setVisible)
        self.focus_panel.attention_requested.connect(lambda: self.day_toggle.setChecked(True))
        workspace.add_header_action("today", self.day_toggle)
        # Retain the existing brief widgets/attributes in Mail; Today is owner work.
        brief_page = workspace._pages.pop("today")
        workspace._pages["mail_current"] = brief_page
        owner_today = QWidget()
        owner_today.setObjectName("ownerTodayPage")
        owner_today.setAccessibleName("Today")
        owner_layout = QVBoxLayout(owner_today)
        owner_layout.setContentsMargins(0, 0, 0, 0)
        owner_layout.setSpacing(0)
        for widget in (self.focus_panel, self.day_area):
            take_widget(widget)
            owner_layout.addWidget(widget)
        mail_preview = QWidget()
        mail_preview.setObjectName("todayMailPreview")
        mail_preview.setAccessibleName("Saved mail preview and explicit review commands")
        mail_preview_layout = QVBoxLayout(mail_preview)
        mail_preview_layout.setContentsMargins(16, 12, 16, 12)
        owner_layout.addWidget(mail_preview)
        self.mail_status = wrap_label("Mail is optional. Your tasks and notes work offline.")
        self.mail_status.setObjectName("todaySavedMailStatus")
        self.mail_status.setAccessibleName("Saved mail overview")
        mail_preview_layout.addWidget(self.mail_status)
        self.open_mail_button = outline_button("Open Mail", "todayOpenMail")
        self.open_mail_button.setAccessibleName("Open Mail current brief")
        self.open_mail_button.clicked.connect(lambda: self._navigate(MailRoute(view="current")))
        mail_preview_layout.addWidget(self.open_mail_button)
        self.yesterday_button = outline_button("Review yesterday", "reviewYesterday")
        self.yesterday_button.setAccessibleName("Explicitly review yesterday's mail")
        self.yesterday_button.clicked.connect(
            lambda: self._request_brief_day(self._local_today() - timedelta(days=1))
        )
        mail_preview_layout.addWidget(self.yesterday_button)
        owner_layout.addStretch(1)
        today_scroll = QScrollArea()
        today_scroll.setObjectName("todayScroll")
        today_scroll.setAccessibleName("Today's saved workspace")
        today_scroll.setWidgetResizable(True)
        today_scroll.setFrameShape(QFrame.Shape.NoFrame)
        today_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        today_scroll.setWidget(owner_today)
        workspace.add_page("today", today_scroll)
        workspace.show_page("today")
        self.mail_view = QComboBox()
        self.mail_view.setObjectName("mailSubview")
        self.mail_view.setAccessibleName("Mail view")
        # Include this navigation control in Cocoa's default text/list Tab mode.
        self.mail_view.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        for label, view in (
            ("Inbox", "inbox"),
            ("Current brief", "current"),
            ("Brief history", "history"),
            ("Saved metadata", "saved"),
            ("Drafts", "drafts"),
        ):
            self.mail_view.addItem(label, view)
        self.mail_view.activated.connect(
            lambda _index: self._navigate(MailRoute(view=self.mail_view.currentData()))
        )
        workspace.header.add_widget(self.mail_view)
        self.mail_view.hide()
        # The run page: step 1 reviews the shortlist, step 2 approves sending.
        self.review_panel = QWidget()
        self.review_panel.setObjectName("reviewPanel")
        self.review_panel.setAccessibleName("Review the shortlist")
        review_layout = QVBoxLayout(self.review_panel)
        review_layout.setContentsMargins(0, 0, 0, 0)
        review_layout.setSpacing(8)
        _step_heading(review_layout, "Step 1 of 2", "Choose what Forewit reads")
        self.review_hint = wrap_label(_review_hint(MAX_SHORTLIST_SIZE), tone="secondary")
        self.review_hint.setObjectName("reviewHint")
        review_layout.addWidget(self.review_hint)
        self.shortlist = SafeList()
        self.shortlist.setObjectName("shortlist")
        self.shortlist.setAccessibleName("Messages selected for analysis")
        self.shortlist.setItemDelegate(ShortlistDelegate(self.shortlist))
        # Rows take the viewport's width, so nothing scrolls sideways.
        self.shortlist.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.shortlist.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.shortlist.itemChanged.connect(self._selection_changed)
        # Up to its rows' height (review() sets it), then it fills the page and scrolls.
        review_layout.addWidget(self.shortlist, 1)
        self.review_button = QPushButton("Co&ntinue with selected messages")
        self.review_button.setObjectName("reviewButton")
        self.review_button.setProperty("variant", "primary")
        self.review_button.setAutoDefault(False)
        review_layout.addWidget(self.review_button, 0, Qt.AlignmentFlag.AlignLeft)
        # Height the list can't use goes below Continue, never between the labels.
        review_layout.addStretch(0)
        self.review_panel.hide()
        self.consent_panel = QWidget()
        self.consent_panel.setObjectName("consentPanel")
        self.consent_panel.setAccessibleName("Consent to send")
        consent_layout = QVBoxLayout(self.consent_panel)
        consent_layout.setContentsMargins(0, 0, 0, 0)
        consent_layout.setSpacing(8)
        self.consent_caption, self.consent_heading = _step_heading(
            consent_layout, "Step 2 of 2", "Approve sending to Groq"
        )
        disclosure_card = HairlineFrame()
        disclosure_card.setObjectName("disclosureCard")
        disclosure_card.setAccessibleName("What will be sent")
        QVBoxLayout(disclosure_card).setContentsMargins(0, 0, 0, 0)
        self.disclosure = wrap_label("")
        self.disclosure.setObjectName("disclosure")
        card_layout = disclosure_card.layout()
        assert card_layout is not None
        card_layout.addWidget(self.disclosure)
        consent_layout.addWidget(disclosure_card)
        self.approve_button = outline_button(
            "&Approve transmission to Groq", "approveButton", mnemonic=True
        )
        self.decline_button = outline_button("&Decline", "declineButton", mnemonic=True)
        answers = QHBoxLayout()
        answers.setSpacing(8)
        for answer in (self.approve_button, self.decline_button):
            answers.addWidget(answer)
        answers.addStretch(1)
        consent_layout.addLayout(answers)
        self.consent_panel.hide()
        run_page = QScrollArea()
        run_page.setObjectName("runPage")
        run_page.setAccessibleName("Review and consent")
        run_page.setWidgetResizable(True)
        run_page.setFrameShape(QFrame.Shape.NoFrame)
        run_content = QWidget()
        run_content.setObjectName("runContent")
        # A centred column, at most _RUN_WIDTH wide.
        centred = QHBoxLayout(run_content)
        centred.setContentsMargins(24, 20, 24, 20)
        column = QWidget()
        column.setObjectName("runColumn")
        column.setMaximumWidth(_RUN_WIDTH)
        run_layout = QVBoxLayout(column)
        run_layout.setContentsMargins(0, 0, 0, 0)
        run_layout.addWidget(self.review_panel, 1)
        run_layout.addWidget(self.consent_panel)
        run_layout.addStretch(0)
        centred.addStretch(1)
        centred.addWidget(column, 1000)
        centred.addStretch(1)
        run_page.setWidget(run_content)
        workspace.add_page("run", run_page)
        self._set_dialog_zones()
        workspace.detail.suggestion_requested.connect(self._request_suggestion)
        workspace.detail.accept_into_requested.connect(self._request_accept_into)
        workspace.detail.proposal_requested.connect(self._request_proposal)
        workspace.detail.reply_requested.connect(self._request_reply)
        workspace.detail.source_requested.connect(self._open_source)
        self.actions_panel = ActionsPanel()
        self.actions_panel.organize_requested.connect(self._open_organization)
        self.actions_panel.group_changed.connect(
            lambda: self.start(self._refresh_actions, cancellable=False)
        )
        self.actions_panel.new_task_requested.connect(self._request_new_task)
        self.new_task_shortcut = QShortcut(QKeySequence("Ctrl+N"), self)
        self.new_task_shortcut.activated.connect(self._request_new_task)
        self.actions_panel.action_requested.connect(self._request_action)
        self.actions_panel.draft_requested.connect(self._request_action_draft)
        self.actions_panel.notes_requested.connect(self._open_task_notes)
        self.actions_panel.step_toggled.connect(self._request_step_done)
        self.actions_panel.step_added.connect(self._request_add_step)
        self.actions_panel.tabs.currentChanged.connect(self._actions_tab_changed)
        # Edge to edge, like Today: the list and the detail meet at a hairline.
        workspace.add_page(
            "actions", _page(self.actions_panel, "actionsPage", "Actions", margins=0)
        )
        workspace.add_header_action("actions", self.actions_panel.new_task_button)
        self.focus_button = outline_button("Plan today", "planFocusButton")
        self.focus_button.setAccessibleName("Choose today's focus")
        self.focus_button.clicked.connect(self._open_focus)
        workspace.add_header_action("actions", self.focus_button)
        self.drafts_panel = DraftsPanel()
        self.capture_inbox = CaptureInbox(self)
        self.capture_inbox.open_requested.connect(self._open_inbox_capture)
        self.capture_inbox.keep_requested.connect(self._keep_capture)
        self.capture_inbox_button = outline_button("Capture inbox", "openCaptureInbox")
        self.capture_inbox_button.setAccessibleName("Review unprocessed quick captures")
        self.capture_inbox_button.clicked.connect(self._open_capture_inbox)
        workspace.header.add_widget(self.capture_inbox_button)
        self.capture_inbox_button.hide()
        self.upcoming = UpcomingDialog(self)
        self._upcoming_read = 0
        self.upcoming.range_requested.connect(self._read_upcoming)
        self.upcoming.open_requested.connect(self._navigate)
        self.upcoming_button = outline_button("Upcoming", "openUpcoming")
        self.upcoming_button.setAccessibleName("Open seven or thirty days of known commitments")
        self.upcoming_button.clicked.connect(self._open_upcoming)
        workspace.add_header_action("today", self.upcoming_button)
        self.weekly_review = WeeklyReviewDialog(self)
        self._review_read = 0
        self.weekly_review.week_requested.connect(self._read_weekly_review)
        self.weekly_review.open_requested.connect(self._navigate)
        self.weekly_review.focus_requested.connect(self._review_focus)
        self.weekly_review.review_requested.connect(self._mark_week)
        self.weekly_review.reflection_requested.connect(self._week_reflection)
        self.weekly_review.schedule_requested.connect(self._review_schedule)
        self.weekly_review_button = outline_button("Weekly review", "openWeeklyReview")
        self.weekly_review_button.setAccessibleName(
            "Review a week's done and open tasks, and plan the next"
        )
        self.weekly_review_button.clicked.connect(self._open_weekly_review)
        workspace.add_header_action("today", self.weekly_review_button)
        self.drafts_panel.draft_requested.connect(self._request_draft)
        self.drafts_panel.preview_requested.connect(self._request_draft_preview)
        workspace.add_page("drafts", _page(self.drafts_panel, "draftsPage", "Drafts", margins=0))
        workspace.add_header_action("drafts", self.drafts_panel.new_button)
        self.notes_page = QWidget()
        self.notes_page.setObjectName("notesPage")
        self.notes_page.setAccessibleName("Notes")
        notes_layout = QVBoxLayout(self.notes_page)
        notes_layout.setContentsMargins(0, 0, 0, 0)
        workspace.add_page("notes", self.notes_page)
        self.insights_page = InsightsPage()
        self.insights_page.open_requested.connect(self._navigate)
        workspace.add_page("insights", self.insights_page)
        self.project_page = ProjectPage()
        self.project_page.manage_requested.connect(self._open_organization)
        self.project_page.task_requested.connect(
            lambda task: self._open_action(
                task.public_id,
                ActionFilter.COMPLETED
                if task.status is ActionStatus.COMPLETED
                else ActionFilter.OPEN,
            )
        )
        self.project_page.note_requested.connect(
            lambda note: self._navigate(
                WritingRoute(public_id=note.public_id, draft_kind=DraftKind.NOTE)
            )
        )
        workspace.add_page("projects", self.project_page)
        workspace.add_page("briefs", _page(self.history_panel, "briefsPage", "Briefs", margins=0))
        self.calendar_panel = CalendarPanel()
        self.inbox_panel = InboxPanel(clock=weak_method(self._now))
        self.inbox_panel.refresh_requested.connect(lambda: self.start(self._refresh_inbox))
        self.inbox_panel.load_more_requested.connect(lambda: self.start(self._load_more_inbox))
        self.inbox_panel.mail_search_requested.connect(
            lambda query: self.start(lambda: self._refresh_inbox(query=query))
        )
        self.inbox_panel.search_requested.connect(self._open_palette)
        self.inbox_panel.page_requested.connect(
            lambda offset: self.start(lambda: self._load_inbox(offset), cancellable=False)
        )
        self.inbox_panel.source_requested.connect(self._open_source)
        self.inbox_panel.wanted_requested.connect(
            lambda message_id, wanted: self.start(
                lambda: self._set_wanted(message_id, wanted), cancellable=False
            )
        )
        workspace.add_page("inbox", self.inbox_panel)
        self.calendar_panel.set_view(self.appearance.calendar_view)  # As the owner last chose.
        self.calendar_panel.set_tasks_shown(self.appearance.calendar_tasks)
        self.calendar_panel.set_clock(weak_method(self._now))
        self.calendar_panel.month_requested.connect(self._request_calendar_month)
        self.calendar_panel.view_requested.connect(self._request_calendar_view)
        self.calendar_panel.event_requested.connect(self._request_event)
        self.calendar_panel.google_preview_requested.connect(self._preview_google_event)
        self.calendar_panel.week_requested.connect(self._request_calendar_week)
        self.calendar_panel.google_requested.connect(self._request_google)
        self.calendar_panel.plan_requested.connect(self._request_planning)
        self.calendar_panel.block_requested.connect(self._request_block)
        self.calendar_panel.scheduling_requested.connect(self._open_scheduling)
        self.calendar_panel.day_requested.connect(self._request_calendar_day)
        self.calendar_panel.hours_requested.connect(self._request_working_hours)
        self.calendar_panel.task_schedule_requested.connect(self._schedule_task)
        self.calendar_panel.task_place_requested.connect(self._place_task)
        self.calendar_panel.tasks_toggled.connect(self._calendar_tasks_toggled)
        workspace.add_page(
            "calendar", _page(self.calendar_panel, "calendarPage", "Calendar", margins=0)
        )
        workspace.add_header_action("calendar", self.calendar_panel.refresh_button)
        workspace.add_header_action("calendar", self.calendar_panel.schedule_button)
        workspace.add_header_action("calendar", self.calendar_panel.new_button)
        # Sidebar counts; each refresh replaces only its own, and a failure keeps them.
        self._counts: dict[str, int | None] = {"actions": None, "waiting": None, "drafts": None}
        # The status strip under the workspace.
        strip = QWidget()
        strip.setObjectName("statusStrip")
        strip.setAccessibleName("Status")
        strip_layout = QHBoxLayout(strip)
        # On the glass under the sheet: in line with the header's title and the sheet's
        # right edge.
        strip_layout.setContentsMargins(16, 6, 8, 6)
        strip_layout.setSpacing(8)
        self.status = wrap_label("Loading saved brief…", tone="secondary", px=SMALL_PX)
        self.status.setObjectName("statusText")
        strip_layout.addWidget(self.status, 1)
        self.undo_button = outline_button("&Undo", "undoButton", mnemonic=True)
        self.undo_button.hide()
        self.undo_button.clicked.connect(lambda: self.start(self._undo_last, cancellable=False))
        strip_layout.addWidget(self.undo_button)
        central = QWidget()
        central.setObjectName("mainWindowContent")
        central.setAccessibleName("Forewit")
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(workspace, 1)
        workspace.footer_bar.set_strip(strip)
        self.status.text_changed.connect(self._status_visibility)
        self.setCentralWidget(central)
        # Dialogs open non-modal behind this cover, so Cmd+Q and the Dock's Quit still reach
        # closeEvent on macOS (a modal dialog's AppKit session drops them).
        self.dialog_guard = DialogGuard(self)
        self.insights_page.dialog_requested.connect(self.dialog_guard.show_dialog)
        # Ctrl+K (Cmd+K on macOS): go to a page, start something, or search local records.
        self.command_palette = CommandPalette(self)
        self._palette_read: asyncio.Task[None] | None = None
        self.command_palette.query_invalidated.connect(self._cancel_search)
        self.command_palette.query_changed.connect(self._search)
        self.command_palette.command_chosen.connect(self._run_command)
        self.command_palette.hit_chosen.connect(self._open_hit)
        self.palette_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self.palette_shortcut.activated.connect(self._open_palette)
        self._search_read = 0  # The newest search wins; an older one's results are dropped.
        self._quit_confirmed = False  # The owner chose to discard unsaved input and quit.
        self._quit_box: QMessageBox | None = None
        sidebar.page_requested.connect(self._request_page)
        self._set_account(None)
        # Google sign-in waits for initialize() to check the saved session, so it never
        # shows for a moment at launch to an owner who is signed in.
        self.connect_button.hide()
        sidebar.settings_requested.connect(self._request_settings)
        self.connect_button.clicked.connect(lambda: self.start(self._connect))
        self.settings_dialog.sign_in_button.clicked.connect(self._sign_in_from_settings)
        self.disconnect_button.clicked.connect(
            lambda: self.start(self._disconnect, cancellable=False)
        )
        self.cached_button.clicked.connect(lambda: self.start(self._open_cached))
        self.latest_button.clicked.connect(
            lambda: self.start(self._back_to_latest, cancellable=False)
        )
        self.generate_button.clicked.connect(self._request_generate)
        self.cancel_button.clicked.connect(self.cancel)
        self.review_button.clicked.connect(self._accept_review)
        self.approve_button.clicked.connect(lambda: self._answer_consent(True))
        self.decline_button.clicked.connect(lambda: self._answer_consent(False))
        self.page_shortcuts: dict[str, QShortcut] = {}
        for number, key in enumerate(PAGE_SHORTCUTS, start=1):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{number}"), self)
            shortcut.activated.connect(partial(self._request_page, key))
            self.page_shortcuts[key] = shortcut
        # Each email's detail has new buttons; they join the Tab order after the list.
        workspace.detail.rebuilt.connect(self._link_tab_order)
        self._link_tab_order()
        self._set_busy(False)

    def _link_tab_order(self) -> None:
        """Tab runs from Sync and review through Cancel, the sidebar's pages, Saved mail,
        Data, Settings, Google sign-in (while signed out), the page shown, then Undo and back to the
        start. Hidden and disabled widgets are skipped.

        The chain starts at Undo, so every widget not named here (the other pages', in
        their own order) falls between Today's last button and Undo. Never walk the focus
        chain from Python: PySide re-parents each wrapper ``nextInFocusChain()`` returns
        under the widget it was called on, and deleting that widget then invalidates it."""
        workspace = self.workspace
        chain: list[QWidget] = [
            self.undo_button,
            self.generate_button,
            self.day_toggle,
            self.cancel_button,
            self.capture_button,
            self.upcoming_button,
            self.weekly_review_button,
            self.capture_inbox_button,
            self.mail_view,
            workspace.sidebar.nav,
            self.cached_button,
            self.data_button,
            self.settings_button,
            self.workspace.sidebar.account_button,
            self.latest_button,
            self.retry_button,
            self.focus_panel.schedule_button,
            self.focus_panel.plan_button,
            self.focus_panel.list,
            self.focus_panel.open_button,
            self.focus_panel.complete_button,
            self.focus_panel.remove_button,
            self.focus_panel.agenda_button,
            self.focus_panel.attention_button,
            self.open_mail_button,
            self.yesterday_button,
            *workspace.metrics.values(),
            self.day_panel.attention.list,
            self.day_panel.agenda.list,
            self.day_panel.replies.list,
            workspace.brief_list,
            *workspace.detail.buttons(),
        ]
        for first, second in itertools.pairwise(chain):
            QWidget.setTabOrder(first, second)

    def _status_visibility(self, text: str) -> None:
        strip = self.status.parentWidget()
        if strip is not None:
            quiet = text.startswith(("Ready.", "Cached Inbox metadata."))
            strip.setVisible(not quiet or not self.undo_button.isHidden())

    def _set_account(self, email: str | None) -> None:
        """The connected Gmail account, or None; Connect shows only without one and
        Disconnect only with one, and the Briefs page follows it."""
        if self._account_email != email:
            self.evidence_dialog.clear()
            self._navigation_generation += 1
            if self._search_read:
                self._search_read += 1
            self._search_account = email
            self.command_palette.open_fresh(self.zone, self._local_today())
        self._account_email = email
        self.command_palette.related.setVisible(email is not None)
        self.workspace.sidebar.set_account(email)
        self.connect_button.setVisible(email is None)
        self.settings_dialog.set_signed_in(email is not None)
        self.history_panel.set_account(email)

    def _set_busy(self, busy: bool) -> None:
        provider_busy = busy or self._local_running()
        self.retry_row.setVisible(not self._ready)
        self.retry_button.setVisible(not self._ready)
        self.retry_button.setEnabled(not busy)
        self.connect_button.setEnabled(not provider_busy)
        self.disconnect_button.setEnabled(not provider_busy)
        self.settings_dialog.sign_in_button.setEnabled(not provider_busy)
        self.generate_button.setEnabled(not provider_busy and self._ready)
        self.cancel_button.setEnabled(self._local_running() or (busy and self._cancellable))
        self.cancel_button.setVisible(provider_busy)
        self.settings_dialog.set_busy(provider_busy)
        self.settings_dialog.stop_button.setEnabled(self.cancel_button.isEnabled())
        self.cached_button.setEnabled(not busy and self._ready)
        self.data_button.setEnabled(not provider_busy and self.data_dialog is not None)
        if self.data_dialog is not None:
            self.data_dialog.set_busy(provider_busy)
        self.history_panel.set_busy(busy)
        self.latest_button.setEnabled(not busy)
        self.cached_dialog.set_busy(busy)
        self.inbox_panel.set_busy(busy)
        self.proposals_dialog.set_busy(busy)
        self.undo_button.setEnabled(not busy)
        self.actions_panel.set_busy(busy)
        self.action_editor.set_busy(busy)
        self.google_event_dialog.delete_button.setEnabled(not busy)
        self.projects_dialog.set_busy(busy)
        self.drafts_panel.set_busy(busy)
        self.calendar_panel.set_busy(busy)
        self.inbox_panel.set_busy(busy)
        self.inbox_panel.refresh.setEnabled(not provider_busy)
        self.event_editor.set_busy(busy)
        self.block_editor.set_busy(busy)
        self.hours_editor.set_busy(busy)

    # Pages. The sidebar shows Today while the review or consent is up on the run page, and
    # Actions or Waiting by the actions page's tab.

    def _gate_pending(self) -> bool:
        """Whether the review or the consent question is waiting for the owner."""
        return any(
            future is not None and not future.done() for future in (self._review, self._consent)
        )

    def _show_page(self, key: str) -> None:
        self._navigation_generation += 1
        if key == "insights":
            self.insights_page.run(self._load_insights())
        self.capture_inbox_button.setVisible(key in ("actions", "notes"))
        mail_views = {
            "inbox": "inbox",
            "mail_current": "current",
            "briefs": "history",
            "drafts": "drafts",
            "run": "current",
        }
        self.mail_view.setVisible(key in mail_views)
        if key in mail_views:
            self.mail_view.setCurrentIndex(self.mail_view.findData(mail_views[key]))
        if key in ("notes", "drafts"):
            take_widget(self.drafts_panel)
            host = self.notes_page if key == "notes" else self.workspace._pages["drafts"]
            if (layout := host.layout()) is not None:
                layout.addWidget(self.drafts_panel)
            self.drafts_panel.show()
        if key == "today":
            self.workspace.show_page("run" if self._gate_pending() else "today")
        elif key in ("actions", "waiting"):
            self.workspace.show_page("actions")
            self.actions_panel.show_view(
                ActionFilter.WAITING if key == "waiting" else ActionFilter.OPEN
            )
            self._actions_tab_changed(self.actions_panel.tabs.currentIndex())
        elif key in ("drafts", "notes"):
            # Notes and Drafts share one page and editor, as Waiting shares Actions.
            notes = key == "notes"
            self.workspace.show_page(key)
            self.drafts_panel.show_view(WritingView.NOTES if notes else WritingView.DRAFTS)
            self.workspace.show_writing_heading(notes=notes)
        else:
            self.workspace.show_page(key)
        self.workspace.sidebar.set_current(self._sidebar_key())
        self.generate_button.setVisible(key in ("today", "mail_current", "run"))
        if key in ("drafts", "notes") and (selected := self.drafts_panel.selected()) is not None:
            self._request_draft_preview(selected)
        if key == "notes":
            self.drafts_panel.new_button.show()
        if key == "calendar":
            self.calendar_panel.refresh_button.setVisible(self._google_mode() == GOOGLE_ON)
            self.workspace.header.title.setText(self.calendar_panel.heading.text())
            self.calendar_panel.heading.hide()
        if key == "mail_current" and self.workspace._digest is not None:
            self.workspace.header.date.setText(
                day_text(self.workspace._digest.local_date, today=self._local_today())
            )

    async def _load_insights(self) -> None:
        backend = await self.backend.insights()
        if not self._closing:
            backend.metrics.google_on = self._google_mode() == GOOGLE_ON
            self.insights_page.attach(backend, self.zone.key, self._projects, self._areas)

    def _sidebar_key(self) -> str:
        """The sidebar row for the page shown."""
        page = self.workspace.current_page()
        if page == "run":
            return "inbox"
        if page == "actions":
            return "waiting" if self.actions_panel.view() is ActionFilter.WAITING else "actions"
        if page in ("drafts", "notes"):
            return "notes" if self.drafts_panel.view() is WritingView.NOTES else "drafts"
        return page

    def _actions_tab_changed(self, _index: int) -> None:
        self._navigation_generation += 1
        if self.workspace.current_page() == "actions":
            self.workspace.sidebar.set_current(self._sidebar_key())
            waiting = self.actions_panel.view() is ActionFilter.WAITING
            self.workspace.show_actions_heading(waiting=waiting)

    def _request_page(self, key: str) -> None:
        route = legacy_page_route(key)
        if route is not None:
            self._navigate(route)

    def _navigation_stamp(self) -> NavigationStamp:
        return NavigationStamp(
            generation=self._navigation_generation, account_email=self._account_email
        )

    def _navigation_current(self, stamp: NavigationStamp) -> bool:
        return not self._closing and stamp == self._navigation_stamp()

    def _navigate(self, route: Route) -> None:
        """One dispatch point; compatibility methods remain available to old callers."""
        if self._closing:
            return
        self._navigation_generation += 1
        if isinstance(route, PageRoute):
            if route.page == "projects":
                self._show_page("projects")
                self._start_or_busy(self._refresh_project_page)
            else:
                self._request_legacy_page(
                    {"tasks": "actions", "mail": "inbox"}.get(route.page, route.page)
                )
        elif isinstance(route, TaskRoute):
            if route.public_id is None:
                self._show_page("actions")
                self.actions_panel.show_view(route.view)
                self._actions_tab_changed(self.actions_panel.tabs.currentIndex())
            else:
                self._show_action_route(route.public_id, route.view)
        elif isinstance(route, WritingRoute):
            self._show_page("notes" if route.draft_kind is DraftKind.NOTE else "drafts")
            stamp = self._navigation_stamp()
            self._start_or_busy(lambda: self._open_draft_by_id(route.public_id, stamp))
        elif isinstance(route, CalendarRoute):
            self._show_calendar_day(route.day)
            self._show_page("calendar")
            self._read_calendar(select=route.entry, day=route.day)
        elif isinstance(route, MailRoute):
            if route.view == "saved":
                self.cached_button.click()
            elif route.view == "current":
                self._show_page("mail_current")
                self.start(self._back_to_latest, cancellable=False)
            else:
                self._request_legacy_page(
                    {
                        "inbox": "inbox",
                        "current": "mail_current",
                        "history": "briefs",
                        "drafts": "drafts",
                    }[route.view]
                )
        elif isinstance(route, MessageRoute):
            if route.account_email != self._account_email:
                self.status.setText("The mail account changed. Search again to open this message.")
                return
            stamp = self._navigation_stamp()
            if route.in_inbox:
                self._start_or_busy(
                    lambda: self._open_mail(route.message_id, route.web_link, stamp)
                )
            elif route.web_link is not None:
                self._open_source(route.web_link)
        elif isinstance(route, BriefRoute):
            # Saved briefs remain readable for disconnected accounts, as before.
            stamp = self._navigation_stamp()
            self._start_or_busy(lambda: self._show_brief(route.account_email, route.day, stamp))
        elif isinstance(route, ProjectRoute):
            self._show_page("projects")
            stamp = self._navigation_stamp()

            async def open_project() -> None:
                await self._refresh_project_page()
                if self._navigation_current(stamp) and not self.project_page.select_project(
                    route.public_id
                ):
                    self.status.setText("That project is no longer available.")

            self._start_or_busy(open_project)
        else:
            assert_never(route)

    def _request_legacy_page(self, key: str) -> None:
        if key == "inbox":
            # The Inbox opens on its list, as Gmail's does; a message opens on a click.
            self.inbox_panel.close_message()
            self._show_page(key)
            self.start(self._load_inbox, cancellable=False)
            return
        if key == "briefs":
            # Briefs loads first; the sidebar moves once its page shows.
            self.workspace.sidebar.set_current(self._sidebar_key())
            if not self._ready:
                self.status.setText(_BRIEFS_UNAVAILABLE)
            elif not self.start(self._open_history) and not self._closing:
                self.status.setText(_BUSY)
            return
        self._show_page(key)
        if key == "today" and self._pending_brief is not None and not self.draft_editor.reply_mode:
            self.start(self._apply_pending_brief, cancellable=False)
        if key == "calendar" and self._calendar_sync_due():
            self._start_calendar_sync()

    def _leave_run_page(self) -> None:
        """Back to Today once neither the review nor the consent is waiting."""
        if not self._gate_pending() and self.workspace.current_page() == "run":
            self._show_page("today")

    def _open_source(self, url: str) -> None:
        if is_gmail_link(url):
            QDesktopServices.openUrl(QUrl(url))

    def _now(self) -> datetime:
        """``now`` as it is at the call (tests replace it), for the panels' clocks."""
        return self.now()

    def _local_today(self) -> date:
        return self.now().astimezone(self.zone).date()

    def _stamp_checked(self) -> None:
        """When the run's sync finished: when its review opened, else (no review) now."""
        self._checked = self.now() if self._synced_at is None else self._synced_at
        self._render_checked()

    def _render_checked(self) -> None:
        """The header's check time: "Checked Gmail at 09:14" today in the owner's zone,
        "Checked Gmail Oct 7 at 23:50" on any other day."""
        if self._checked is None:
            return
        local = self._checked.astimezone(self.zone)
        if local.date() == self._local_today():
            text = f"Checked Gmail at {local:%H:%M}"
        else:
            day = month_day(local.date(), today=self._local_today())
            text = f"Checked Gmail {day} at {local:%H:%M}"
        self.workspace.header.set_status(text)

    def _minute_tick(self) -> None:
        """When the owner's day has changed since the views were built: the check time
        gains its date and the brief's chips recount in place at once, and the actions and
        the Briefs page reload through ``start()``. While another operation runs, that
        reload is held and retried on each tick until it starts. A change of the system's
        zone, when the owner's follows it, is handled the same way."""
        zone_changed = self._follow_system_zone()
        today = self._local_today()
        self.insights_page.follow_day(today, self.zone.key)
        if self._day is not None and (today != self._day or zone_changed):
            self._render_checked()
            self.workspace.set_today(today, self.zone)
            self._day_refresh_pending = True
            # Current local focus must not wait for an email/review foreground slot.
            self._read_focus()
        self._day = today
        if self._day_refresh_pending:
            self._day_refresh_pending = not self.start(self._refresh_for_new_day, cancellable=False)

    def _follow_system_zone(self) -> bool:
        """With no zone saved, the owner's zone is the system's: when that changed while the
        window was open (a laptop that travelled), take it up. True when it changed."""
        if not self._system_zone:
            return False
        zone = resolve_timezone(None)
        if zone.key == self.zone.key:
            return False
        self.zone = zone
        set_owner_zone(zone)
        self.inbox_panel.set_zone(zone)
        self._set_dialog_zones()
        return True

    async def _refresh_for_new_day(self) -> None:
        """What counts from the day: the actions' due labels, the Briefs page's missed days
        and the days it can brief, and the calendar's Today and default week. Each keeps
        what it showed if it can't be read."""
        await self._refresh_actions()
        await self._reload_history()
        if self._calendar_week is not None:
            self._show_calendar_week(self._calendar_week)  # Now this week: follow today.
        if self._calendar_month is not None:
            self._show_calendar_month(self._calendar_month)  # Now this month: follow today.
        await self._refresh_calendar()

    def _set_counts(self, **counts: int | None) -> None:
        self._counts.update(counts)
        self.workspace.sidebar.set_counts(
            self._counts["actions"], self._counts["waiting"], self._counts["drafts"]
        )

    async def _open_data(self) -> None:
        if self.draft_editor.embedded:
            await self.draft_writes.drain()
            if not await self._save_inline_draft():
                self.status.setText("Resolve the failed draft save before managing data.")
                return
            self.draft_editor.force_close()
            self.draft_editor.draft = None
            self.draft_editor.embedded = False
            self.drafts_panel.editor_host.setCurrentIndex(0)
        if self._unsaved_drafts:
            self.status.setText("Resolve the failed draft save before managing data.")
            return
        if (
            self.action_editor.isVisible()
            or self.draft_editor.isVisible()
            or self.event_editor.isVisible()
            or self.block_editor.isVisible()
            or self.hours_editor.isVisible()
            or self.scheduling_dialog.isVisible()
            or self.planning_dialog.isVisible()
            or self.breakdown_dialog.isVisible()
            or not self.draft_writes.idle
        ):
            self.status.setText(
                "Close the editors and let pending saves finish before managing data."
            )
            return
        if self.data_dialog is not None:
            accounts = await self.backend.cached_accounts() if self._ready else ()
            if not self._closing:
                self.data_dialog.configure(accounts, available=self._ready)
                self.dialog_guard.show_dialog(self.data_dialog)

    def _run_data(self, operation: Callable[[], Awaitable[None]]) -> bool:
        if self.data_dialog is None:
            return False
        dialog = self.data_dialog
        return self.start(lambda: dialog.guarded(operation), cancellable=False)

    def _request_restore(self, path: Path, metadata: BackupMetadata) -> None:
        self.pending_restore = (path, metadata)
        self.close()

    async def _refresh_data(self) -> None:
        self.backend.reset_inbox_browsing()
        self._navigation_generation += 1
        self._search_read += 1
        self.command_palette.open_fresh(self.zone, self._local_today())
        if self._closing:
            return
        self.inbox_panel.clear()
        self._offer_undo()
        self._shown = None
        self.viewing.hide()
        saved = await self.backend.load_saved()
        if saved is None:
            self.workspace.clear("")
        else:
            await self._show_digest(saved)
        await self._refresh_actions()
        await self._refresh_drafts()
        self.cached_dialog.reject()
        await self._reload_history()
        self.proposals_dialog.reject()
        if self.data_dialog is not None:
            self.data_dialog.configure(await self.backend.cached_accounts(), available=True)

    def _offer_undo(
        self, label: str | None = None, operation: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Offer to undo the latest change, or clear the offer when called without one."""
        self._undo = None if label is None or operation is None else (label, operation)
        self._block_move = None  # A new offer, or none: the next block move starts afresh.
        self.undo_button.setText("&Undo" if self._undo is None else f"&{self._undo[0]}")
        self.undo_button.setVisible(self._undo is not None)
        self._status_visibility(self.status.text())

    def _note_not_refreshed(self, exc: Exception) -> None:
        """The change itself was saved; only the view is out of date."""
        log_failure(exc)
        if _NOT_REFRESHED not in self.status.text():
            self.status.setText(f"{self.status.text()} {_NOT_REFRESHED}".strip())

    def _set_shown(self, shown: tuple[str, date] | None) -> None:
        """Show the latest brief (None), or say which past brief is shown."""
        self._shown = shown
        self.viewing.setVisible(shown is not None)
        if shown is not None:
            self.viewing_label.setText(
                f"Viewing the brief for {day_text(shown[1], today=self._local_today())}."
            )

    async def _reload_brief(self) -> None:
        """Reload the brief shown: the latest, or the past brief being viewed."""
        shown = self._shown
        try:
            saved = await (
                self.backend.load_saved() if shown is None else self.backend.load_brief(*shown)
            )
        except Exception as exc:
            self._note_not_refreshed(exc)
            return
        if saved is None and shown is not None:
            self._set_shown(None)  # That brief is gone; show the latest instead.
            await self._reload_brief()
            return
        if saved is not None:
            await self._show_digest(saved)

    async def _show_digest(
        self,
        digest: DailyDigest,
        *,
        defer_if_writing: bool = False,
        stamp: NavigationStamp | None = None,
    ) -> None:
        """Every brief is shown here, with the actions that continue its threads and the
        updates its emails propose; when either can't be read, the brief is shown without it."""
        if defer_if_writing and self._inline_draft_open() and self.draft_editor.reply_mode:
            self._pending_brief = digest
            self.workspace.defer_brief_update()
            return
        links: dict[str, tuple[ThreadLink, ...]] | None
        try:
            links = await self.backend.brief_links(digest)
        except Exception as exc:
            log_failure(exc)
            links = None
        proposals: dict[str, tuple[ActionProposal, ...]] | None
        try:
            proposals = await self.backend.brief_proposals(digest)
        except Exception as exc:
            log_failure(exc)
            proposals = None
        if stamp is not None and not self._navigation_current(stamp):
            return
        self._pending_brief = None  # An explicit/newer view supersedes any deferred update.
        self.workspace.show_digest(
            digest,
            links=links,
            proposals=proposals,
            owner_zone=self.zone,
            today=self._local_today(),
        )
        if digest.local_date == self._local_today():
            self.mail_status.setText(coverage_line(digest))

    async def _apply_pending_brief(self) -> None:
        digest, self._pending_brief = self._pending_brief, None
        if digest is not None:
            await self._show_digest(digest)

    async def _refresh_actions(self) -> None:
        self.evidence_dialog.clear()
        self.insights_page.refresh()
        now = self.now()
        today = now.astimezone(self.zone).date()
        try:
            projects, areas, tags, people = await self.backend.list_organization()
            self._projects, self._areas = projects, areas
            self.action_editor.set_projects(self._projects)
            self.drafts_panel.show_projects(self._projects)
            self.draft_editor.show_projects(self._projects)
            self.action_editor.set_tags(tags)
            self.actions_panel.show_groups(self._projects, self._areas, tags, people)
            group, group_id = self.actions_panel.grouping()
            for view in ActionFilter:
                # Waiting shows no filter, so the Actions page's never narrows it (B08).
                filtered = group != "all" and view is not ActionFilter.WAITING
                actions = (
                    await self.backend.list_grouped_actions(view, group, group_id)
                    if filtered
                    else await self.backend.list_actions(view)
                )
                # Only the completed list is capped; say so when more exist.
                total = (
                    (
                        await self.backend.count_grouped_actions(view, group, group_id)
                        if filtered
                        else await self.backend.count_actions(view)
                    )
                    if view is ActionFilter.COMPLETED and len(actions) >= COMPLETED_LIST_LIMIT
                    else None
                )
                self.actions_panel.show_actions(
                    view, actions, today=today, zone=self.zone, now=now, total=total
                )
                if view is ActionFilter.OPEN:
                    self._set_counts(
                        actions=await self.backend.count_actions(view) if filtered else len(actions)
                    )
                elif view is ActionFilter.WAITING:
                    self._set_counts(waiting=len(actions))
        except Exception as exc:
            self._note_not_refreshed(exc)
        await self._refresh_day()
        if self.workspace.current_page() == "projects":
            await self._refresh_project_page()

    async def _refresh_drafts(self) -> None:
        try:
            drafts = await self.backend.list_drafts()
            self.drafts_panel.show_drafts(drafts, self.zone, self._local_today())
            self._set_counts(drafts=self.drafts_panel.totals()[WritingView.DRAFTS])
            if self.workspace.current_page() == "projects":
                self.project_page.show_records(self._projects, self.project_page._tasks, drafts)
        except Exception as exc:
            self._note_not_refreshed(exc)

    async def _refresh_project_page(self) -> None:
        stamp = self._navigation_stamp()
        projects = await self.backend.list_projects()
        tasks = tuple(
            task
            for group in [await self.backend.list_actions(view) for view in ActionFilter]
            for task in group
        )
        notes = await self.backend.list_drafts()
        if self._navigation_current(stamp):
            self.project_page.show_records(projects, tasks, notes)

    def _open_upcoming(self) -> None:
        self.dialog_guard.show_dialog(self.upcoming)
        self._read_upcoming(self.upcoming.range.currentData())

    # The weekly review (P5-1): local records only; each change is one the owner chose.

    def _open_weekly_review(self) -> None:
        if self._closing:
            return
        self.dialog_guard.show_dialog(self.weekly_review)
        today = self._local_today()
        self.weekly_review.request(week_start(today), today)

    def _read_weekly_review(self, week: object) -> None:
        if not isinstance(week, date):
            return
        self._review_read += 1
        generation, zone = self._review_read, self.zone

        async def read() -> None:
            try:
                shown = await self.backend.weekly_review(week, zone)
            except Exception as exc:
                log_failure(exc)
                if generation == self._review_read and not self._closing:
                    self.weekly_review.show_failure("Could not read the week. Reopen to retry.")
                return
            if generation == self._review_read and zone == self.zone and not self._closing:
                self.weekly_review.show_review(shown, zone, self._local_today())

        self._review_task(read())

    def _review_task(self, work: Coroutine[object, object, None]) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _review_changed(self, text: str) -> None:
        if not self._closing:
            self.weekly_review.show_failure(text)
            if self.weekly_review.week is not None:
                self._read_weekly_review(self.weekly_review.week)

    def _mark_week(self, reviewed: bool) -> None:
        shown = self.weekly_review.shown
        if shown is None:
            return
        revision = None if shown.record is None else shown.record.revision

        async def mark() -> None:
            try:
                await self.backend.mark_week_reviewed(shown.week_start, revision, reviewed)
            except Exception as exc:
                log_failure(exc)
                self._review_changed("The review changed or could not be saved. Showing it again.")
                return
            self._review_changed("Week marked reviewed." if reviewed else "Review mark cleared.")

        self._review_task(mark())

    def _week_reflection(self) -> None:
        shown = self.weekly_review.shown
        if shown is None:
            return
        record = shown.record
        if record is not None and record.reflection_note_public_id:
            self.weekly_review.reject()
            self._navigate(
                WritingRoute(public_id=record.reflection_note_public_id, draft_kind=DraftKind.NOTE)
            )
            return
        revision = None if record is None else record.revision

        async def write() -> None:
            try:
                note = await self.backend.create_draft(DraftKind.NOTE)
                await self.backend.attach_week_reflection(
                    shown.week_start, revision, note.public_id
                )
            except Exception as exc:
                log_failure(exc)
                self._review_changed("Could not start the reflection note. Try again.")
                return
            if not self._closing:
                self.weekly_review.reject()
                self._navigate(WritingRoute(public_id=note.public_id, draft_kind=DraftKind.NOTE))

        self._review_task(write())

    def _review_focus(self, task_id: str, day: object) -> None:
        if not isinstance(day, date):
            return
        zone = self.zone

        async def add() -> None:
            try:
                summary = await self.backend.today_summary(day, zone, utc_now())
                plan = summary.focus or DayPlan(day=day)
                await self.backend.select_day_task(day, zone, task_id, plan.revision)
            except Exception as exc:
                log_failure(exc)
                self._review_changed("Could not add the task to that day's focus.")
                return
            self._review_changed("Added to focus. Task dates are unchanged.")
            if not self._closing:
                await self._refresh_day()

        self._review_task(add())

    def _review_schedule(self, start: object) -> None:
        """Suggest time for the week after the one reviewed (P5-3): its dates from today on,
        with that week's focus tasks chosen. Only a read happens here; Suggest time's own
        review and Apply decide the rest."""
        if not isinstance(start, date) or self._closing:
            return
        today = self._local_today()
        first, last = max(start, today), start + timedelta(days=WEEK_DAYS - 1)
        if last < today:
            return

        async def read() -> None:
            try:
                plans = await self.backend.day_plans(first, last)
            except Exception as exc:
                log_failure(exc)
                if not self._closing:
                    self.weekly_review.show_failure("Could not read next week's focus.")
                return
            if self._closing or self.weekly_review.isHidden():
                return
            if not (demands := focus_demands(plans)):
                self.weekly_review.show_failure(NEXT_WEEK_NOTHING)
                return
            self.weekly_review.reject()
            self.scheduling_dialog.open_range(first, last, first, demands, today=today)
            self.dialog_guard.show_dialog(self.scheduling_dialog)

        self._review_task(read())

    def _read_upcoming(self, days: int) -> None:
        self._upcoming_read += 1
        generation, day, zone = self._upcoming_read, self._local_today(), self.zone

        async def read() -> None:
            try:
                shown = await self.backend.calendar_range(day, day + timedelta(days=days - 1), zone)
            except Exception as exc:
                log_failure(exc)
                if generation == self._upcoming_read and not self._closing:
                    self.upcoming.status.setText(
                        "Could not read saved commitments. Reopen to retry."
                    )
                return
            if (
                generation == self._upcoming_read
                and day == self._local_today()
                and zone == self.zone
                and not self._closing
            ):
                self.upcoming.show_upcoming(overview(shown, zone))

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _open_capture_inbox(self) -> None:
        self.capture_inbox.kind.setCurrentIndex(
            2 if self.workspace.current_page() == "notes" else 1
        )
        self.dialog_guard.show_dialog(self.capture_inbox)
        self.draft_writes.run(self._refresh_capture_inbox)

    async def _refresh_capture_inbox(self) -> None:
        self.capture_inbox.show_records(await self.backend.capture_inbox())

    def _open_inbox_capture(self, record: object) -> None:
        self.capture_inbox.reject()
        self._open_captured(record)

    def _keep_capture(self, record: object) -> None:
        if not isinstance(record, (Action, Draft)):
            return

        async def keep() -> None:
            if isinstance(record, Draft) and not await self._save_inline_draft():
                return
            try:
                saved = await self.backend.keep_capture(record)
            except CaptureConflictError as exc:
                self.capture_inbox.status.setText(str(exc))
            else:
                self.capture_inbox.status.setText("Kept as is. No organization or date required.")
                if (
                    isinstance(saved, Draft)
                    and self.draft_editor.draft is not None
                    and self.draft_editor.draft.public_id == saved.public_id
                ):
                    self.draft_editor.saved(saved, saved.content())
            await self._refresh_capture_inbox()
            await self._refresh_actions()
            await self._refresh_drafts()

        self.draft_writes.run(keep)

    def _refresh_proposals_dialog(self) -> None:
        """An open Proposals dialog follows the action's latest state."""
        dialog = self.proposals_dialog
        public_id = dialog.action_public_id
        if dialog.isVisible() and public_id is not None:
            dialog.show_proposals(
                self.actions_panel.action_with_id(public_id), self.zone, self._local_today()
            )

    async def _refresh_views(self) -> None:
        self.insights_page.refresh()
        await self._reload_brief()
        await self._refresh_actions()
        await self._refresh_drafts()
        await self._refresh_calendar()
        self._refresh_proposals_dialog()

    async def _stale(self, exc: Exception) -> None:
        log_failure(exc)
        self.status.setText("That changed or is no longer available; the view was reloaded.")
        await self._refresh_views()

    async def _unless_stale[T](self, call: Awaitable[T], *, explain: bool = False) -> T | _Gone:
        """``call``'s result, or _GONE when what it changes is stale: then the view reloads
        and says so. With ``explain``, an action conflict shows its own static message."""
        try:
            return await call
        except _STALE as exc:
            if explain and isinstance(exc, ActionConflictError):
                log_failure(exc)
                self.status.setText(str(exc))  # Static; names no action or mail.
                await self._refresh_views()
            else:
                await self._stale(exc)
            return _GONE

    def _start_from_link(self, operation: Callable[[], Awaitable[None]]) -> None:
        """Brief links stay clickable while busy, so a refused click says why."""
        if not self.start(operation, cancellable=False) and not self._closing:
            self.status.setText(_BUSY)

    def _request_suggestion(self, kind: str, suggestion_id: int) -> None:
        if kind == ACCEPT:
            self._start_from_link(lambda: self._accept_suggestion(suggestion_id))
        elif kind == DISMISS:
            self._start_from_link(lambda: self._dismiss_suggestion(suggestion_id))

    async def _accept_suggestion(self, suggestion_id: int) -> None:
        action = await self._unless_stale(self.backend.accept_suggestion(suggestion_id))
        if action is _GONE:
            return
        public_id, revision = action.public_id, action.revision
        self._offer_undo("Undo accept", lambda: self.backend.unaccept_action(public_id, revision))
        self.status.setText(f"Accepted: {action.title}. It stays open until you complete it.")
        await self._refresh_views()

    def _request_accept_into(self, suggestion_id: int, public_id: str, revision: int) -> None:
        self._start_from_link(lambda: self._accept_into(suggestion_id, public_id, revision))

    async def _accept_into(self, suggestion_id: int, public_id: str, revision: int) -> None:
        """Add the suggestion's email to an action that continues its thread, with Undo when
        that changed anything."""
        result = await self._unless_stale(
            self.backend.accept_into(suggestion_id, public_id, revision), explain=True
        )
        if result is _GONE:
            return
        action = result.action
        if not result.changed:  # Already there: nothing to undo.
            self.status.setText(f"Already added to: {action.title}.")
            await self._refresh_views()
            return

        async def undo() -> None:
            await self.backend.undo_accept_into(
                suggestion_id,
                action.public_id,
                action.revision,
                result.source_added,
                previous=result.previous,
            )

        self._offer_undo("Undo add", undo)
        self.status.setText(f"Added to: {action.title}.")
        await self._refresh_views()

    def _request_proposal(self, kind: str, proposal_id: int, revision: int) -> None:
        if kind == APPLY:
            self._start_from_link(lambda: self._apply_proposal(proposal_id, revision))
        elif kind == DISMISS:
            self._start_from_link(lambda: self._dismiss_proposal(proposal_id))

    def _request_apply_from_dialog(self, proposal_id: int) -> None:
        proposal = self.proposals_dialog.proposal(proposal_id)
        if proposal is not None:
            revision = proposal.action_revision
            self._start_from_link(lambda: self._apply_proposal(proposal_id, revision))

    async def _apply_proposal(self, proposal_id: int, revision: int) -> None:
        """Apply a proposal the owner chose, at the action revision they saw, with Undo."""
        action = await self._unless_stale(
            self.backend.apply_proposal(proposal_id, revision), explain=True
        )
        if action is _GONE:
            return
        applied_revision = action.revision

        async def undo() -> None:
            await self.backend.undo_apply_proposal(proposal_id, applied_revision)

        self._offer_undo("Undo apply", undo)
        self.status.setText(f"Applied to: {action.title}.")
        await self._refresh_views()

    async def _dismiss_proposal(self, proposal_id: int) -> None:
        dismiss = self.backend.dismiss_proposal(proposal_id)
        if await self._unless_stale(dismiss, explain=True) is _GONE:
            return
        self._offer_undo("Undo dismiss", lambda: self.backend.restore_proposal(proposal_id))
        self.status.setText("Proposal dismissed. It won't be proposed again.")
        await self._refresh_views()

    async def _dismiss_suggestion(self, suggestion_id: int) -> None:
        if await self._unless_stale(self.backend.dismiss_suggestion(suggestion_id)) is _GONE:
            return
        self._offer_undo("Undo dismiss", lambda: self.backend.restore_suggestion(suggestion_id))
        self.status.setText("Suggestion dismissed. It won't be suggested again for this email.")
        await self._refresh_views()

    async def _undo_last(self) -> None:
        if self._undo is None:
            return
        operation = self._undo[1]
        self._offer_undo()
        try:
            await operation()
        except _STALE as exc:
            log_failure(exc)
            self.status.setText("Can't undo: it has changed since then.")
            await self._refresh_views()
            return
        self.status.setText("Undone.")
        await self._refresh_views()

    async def _read_evidence(self, action: Action) -> None:
        email = self._account_email
        generation = self._navigation_generation
        evidence = await self._unless_stale(self.backend.task_evidence(action.public_id, email))
        if (
            evidence is _GONE
            or self._closing
            or self._cancel.is_set()
            or email != self._account_email
            or generation != self._navigation_generation
            or action != self.actions_panel.selected()
        ):
            return
        if evidence.revision != action.revision or evidence.task_id != action.public_id:
            self.status.setText("This task changed. Review its saved details again.")
            await self._refresh_actions()
            return
        self.evidence_dialog.present(evidence, self.zone)
        self.dialog_guard.show_dialog(self.evidence_dialog)

    def _request_action(self, kind: str, action: Action) -> None:
        if kind == EDIT:
            if self.action_editor.embedded and self.action_editor.has_unsaved_input():
                # Editing loads the action into the same editor, over the new task's input.
                self.actions_panel.detail_host.setCurrentWidget(self.action_editor)
                self.status.setText("Save or cancel the new task first.")
                return
            self.action_editor.set_embedded(None, window=self)
            self.action_editor.edit(action, self.now().astimezone(self.zone).date(), self.zone)
            self.dialog_guard.show_dialog(self.action_editor)
        elif kind == COMPLETE:
            self.start(lambda: self._complete_action(action), cancellable=False)
        elif kind == REOPEN:
            self.start(lambda: self._reopen_action(action), cancellable=False)
        elif kind == SKIP:
            self.start(lambda: self._skip_action(action), cancellable=False)
        elif kind == DELETE:
            self.start(lambda: self._delete_action(action), cancellable=False)
        elif kind == SEEN:
            self.start(lambda: self._mark_seen(action), cancellable=False)
        elif kind == PROPOSALS:
            self.proposals_dialog.show_proposals(action, self.zone, self._local_today())
            self.dialog_guard.show_dialog(self.proposals_dialog)
        elif kind == EVIDENCE:
            self.start(lambda: self._read_evidence(action), cancellable=True)
        elif kind == BREAKDOWN:
            self._request_breakdown(action)
        elif kind == SCHEDULE:
            today = self._local_today()
            target = action.target_date
            self._open_new_block(
                action.public_id, target if target is not None and target > today else today
            )

    def _open_organization(self) -> None:
        if self._closing or self._dialog_open() or (self.task is not None and not self.task.done()):
            return
        self.projects_dialog.show_records(self._projects, self._areas)
        self.projects_dialog.open()
        self.start(self._load_organization, cancellable=False)

    async def _load_organization(self) -> None:
        try:
            projects = await self.backend.list_projects()
            areas = await self.backend.list_areas()
        except Exception as exc:
            log_failure(exc)
            self.projects_dialog.status.setText("Could not reload. Close and reopen to retry.")
            return
        self._projects, self._areas = projects, areas
        self.projects_dialog.show_records(projects, areas)

    def _cache_organization(self, saved: Project | LifeArea) -> None:
        if isinstance(saved, Project):
            self._projects = tuple(
                item for item in self._projects if item.public_id != saved.public_id
            ) + (saved,)
        else:
            self._areas = tuple(
                item for item in self._areas if item.public_id != saved.public_id
            ) + (saved,)

    def _request_save_organization(
        self, kind: str, public_id: str | None, revision: int | None, edit: AreaEdit
    ) -> None:
        self.start(
            lambda: self._save_organization(kind, public_id, revision, edit), cancellable=False
        )

    async def _save_organization(
        self, kind: str, public_id: str | None, revision: int | None, edit: AreaEdit
    ) -> None:
        try:
            saved = await self.backend.save_organization(kind, public_id, revision, edit)
        except Exception as exc:
            log_failure(exc)
            self.projects_dialog.status.setText(
                "Could not save. Your input is still here. "
                "Retry, or discard edits and reopen to reload."
            )
            return
        self._offer_undo()
        self._cache_organization(saved)
        await self._refresh_views()
        self.projects_dialog.show_records(self._projects, self._areas, saved.public_id)
        self.projects_dialog.status.setText("Saved.")
        self.status.setText("Organization saved.")

    def _request_archive_project(self, project: Project, archived: bool) -> None:
        self.start(lambda: self._archive_project(project, archived), cancellable=False)

    async def _archive_project(self, project: Project, archived: bool) -> None:
        try:
            saved = await self.backend.archive_project(
                project.public_id, project.revision, archived
            )
        except ProjectConflictError:
            self.projects_dialog.status.setText(
                "That project changed. Close and reopen to reload it."
            )
            return
        self._offer_undo()
        self._cache_organization(saved)
        await self._refresh_views()
        self.projects_dialog.show_records(self._projects, self._areas, project.public_id)
        self.status.setText(
            "Project archived. Its tasks remain." if archived else "Project reopened."
        )

    def _request_delete_area(self, area: LifeArea) -> None:
        self.start(lambda: self._delete_area(area), cancellable=False)

    async def _delete_area(self, area: LifeArea) -> None:
        try:
            await self.backend.delete_area(area.public_id, area.revision)
        except ProjectConflictError:
            self.projects_dialog.status.setText("That area changed. Close and reopen to reload it.")
            return
        self._offer_undo()
        self._areas = tuple(item for item in self._areas if item.public_id != area.public_id)
        self._projects = tuple(
            item.model_copy(
                update={"area_public_id": None, "area_name": None, "revision": item.revision + 1}
            )
            if item.area_public_id == area.public_id
            else item
            for item in self._projects
        )
        await self._refresh_views()
        self.projects_dialog.show_records(self._projects, self._areas)
        self.status.setText("Life area removed. Its projects and tasks remain.")

    def _request_new_task(self) -> None:
        if self._closing or (self.task is not None and not self.task.done()) or self._dialog_open():
            return
        # On the Waiting page a new task starts there, as someone else's to do (B08); read it
        # before showing the page, which shows Open for "actions".
        waiting = self._sidebar_key() == "waiting"
        self._show_page("waiting" if waiting else "actions")
        if self.action_editor.embedded and self.action_editor.has_unsaved_input():
            self.actions_panel.detail_host.setCurrentWidget(self.action_editor)
            return
        self.action_editor.set_embedded(self.actions_panel.detail_host, window=self)
        self.action_editor.new_task(self._local_today(), self.zone, waiting=waiting)
        self.actions_panel.detail_host.addWidget(self.action_editor)
        self.actions_panel.detail_host.setCurrentWidget(self.action_editor)
        self.action_editor.show()

    def _action_editor_finished(self, _result: int) -> None:
        if self.action_editor.embedded:
            self.actions_panel.detail_host.setCurrentWidget(self.actions_panel.detail)

    def _request_create_action(
        self,
        edit: ActionEdit,
        steps: Sequence[StepEdit],
        repeat: RepeatRule | None = None,
        deadline: DeadlineChange | None = None,
    ) -> None:
        started = self.start(
            lambda: self._create_action(edit, steps, repeat, deadline), cancellable=False
        )
        if not started and not self._closing:
            self.action_editor.keep_open(_BUSY)

    async def _create_action(
        self,
        edit: ActionEdit,
        steps: Sequence[StepEdit],
        repeat: RepeatRule | None = None,
        deadline: DeadlineChange | None = None,
    ) -> None:
        try:
            created = await self.backend.create_action(
                edit, steps, repeat, deadline, command_id=self.action_editor.creation_command_id
            )
        except (ActionRepeatError, ActionCreateConflictError) as exc:
            if not self._closing:
                self.action_editor.keep_open(str(exc))  # Static: why the repeat can't be.
            return
        except Exception:
            if not self._closing:
                self.action_editor.keep_open(_EDITOR_FAILED)
            raise
        self.action_editor.finish_saved()
        self.actions_panel.clear_group()
        self._offer_undo()
        self.status.setText(f"Created: {created.title}.")
        if created.status is ActionStatus.SKIPPED:
            self.status.setText(f"Already saved and skipped: {created.title}.")
        self.actions_panel.show_view(
            ActionFilter.COMPLETED
            if created.status is ActionStatus.COMPLETED
            else ActionFilter.OPEN
            if created.ownership is ActionOwnership.MINE
            else ActionFilter.WAITING
        )
        await self._refresh_views()
        self.actions_panel.select_action(created.public_id)

    def _request_save_action(
        self,
        action: Action,
        edit: ActionEdit,
        steps: Sequence[StepEdit] | None,
        repeat: RepeatEdit | None = None,
        deadline: DeadlineChange | None = None,
    ) -> None:
        started = self.start(
            lambda: self._save_action(action, edit, steps, repeat, deadline), cancellable=False
        )
        if not started and not self._closing:
            self.action_editor.keep_open(_BUSY)

    def _next_repeat(self, closed: Action) -> str:
        """ "Next Fri Oct 16." when closing a repeating task made its next occurrence, else
        nothing."""
        day = None if closed.repeat is None else closed.repeat.next_date
        return "" if day is None else f" Next {day_text(day, today=self._local_today())}."

    async def _complete_action(self, action: Action) -> None:
        done = await self._unless_stale(
            self.backend.complete_action(action.public_id, action.revision)
        )
        if done is _GONE:
            return

        async def undo() -> None:
            await self.backend.undo_action_status(done.public_id, done.revision)

        self._offer_undo("Undo complete", undo)
        self.status.setText(f"Completed: {done.title}.{self._next_repeat(done)}")
        await self._refresh_views()

    async def _skip_action(self, action: Action) -> None:
        skipped = await self._unless_stale(
            self.backend.skip_action(action.public_id, action.revision)
        )
        if skipped is _GONE:
            return

        async def undo() -> None:
            await self.backend.undo_action_status(skipped.public_id, skipped.revision)

        self._offer_undo("Undo skip", undo)
        self.status.setText(f"Skipped: {skipped.title}.{self._next_repeat(skipped)}")
        await self._refresh_views()

    async def _reopen_action(self, action: Action) -> None:
        opened = await self._unless_stale(
            self.backend.reopen_action(action.public_id, action.revision)
        )
        if opened is _GONE:
            return

        async def undo() -> None:
            await self.backend.undo_action_status(opened.public_id, opened.revision)

        self._offer_undo("Undo reopen", undo)
        self.status.setText(f"Reopened: {opened.title}.")
        await self._refresh_views()

    async def _delete_action(self, action: Action) -> None:
        if (
            await self._unless_stale(self.backend.delete_action(action.public_id, action.revision))
            is _GONE
        ):
            return
        public_id = action.public_id

        async def undo() -> None:
            await self.backend.restore_action(public_id)

        self._offer_undo("Undo delete", undo)
        self.status.setText(f"Deleted: {action.title}.")
        await self._refresh_views()

    async def _mark_seen(self, action: Action) -> None:
        marked = await self._unless_stale(
            self.backend.mark_thread_seen(action.public_id, action.revision)
        )
        if marked is _GONE:
            return
        self._offer_undo()  # Like an edit, it has no undo; an older offer could be stale.
        self.status.setText(f"Marked seen: {marked.title}.")
        await self._refresh_views()

    def _request_step_done(self, action: Action, step_id: int, done: bool) -> None:
        """A tick that can't start now, while another operation runs, is put back and says
        why (B04). The box is set back, not remade: this runs within its own click."""
        if not self.start(lambda: self._set_step_done(action, step_id, done), cancellable=False):
            if not self._closing:
                self.status.setText(_BUSY)
            self.actions_panel.detail.put_back_step(step_id, done)

    async def _set_step_done(self, action: Action, step_id: int, done: bool) -> None:
        """Tick or untick one step in place (B04). Like an edit it has no Undo: ticking the
        step again undoes it."""
        try:
            saved = await self._unless_stale(
                self.backend.set_step_done(action.public_id, action.revision, step_id, done),
                explain=True,
            )
        except Exception:
            self.actions_panel.detail.put_back_step(step_id, done)  # Shown as stored again.
            raise  # _run logs it and reports the failure.
        if saved is _GONE:
            return
        self._offer_undo()  # An older offer would refer to a past revision.
        self.status.setText(steps_status(saved))
        await self._refresh_plan()

    def _request_add_step(self, action: Action, text: str) -> None:
        started = self.start(lambda: self._add_step(action, text), cancellable=False)
        if not started and not self._closing:
            self.status.setText(_BUSY)  # The step stays in its field to add again.

    async def _add_step(self, action: Action, text: str) -> None:
        """Add a step in place (B04); the field keeps the text until it is saved, and a step
        that can't be added says why."""
        added = await self._unless_stale(
            self.backend.add_step(action.public_id, action.revision, text), explain=True
        )
        if added is _GONE:
            return
        self.actions_panel.detail.clear_added_step(added.public_id, text)
        self._offer_undo()  # Like an edit, it has no undo; an older offer could be stale.
        self.status.setText(f"Step added: {added.title}.")
        await self._refresh_plan()

    async def _refresh_plan(self) -> None:
        """After a step changes (B04), what shows the action or its revision reads it again:
        the brief's links and proposals, the action lists with Your day, and an open
        Proposals dialog. Drafts and the calendar, which no step changes, stay as they are."""
        await self._reload_brief()
        await self._refresh_actions()
        self._refresh_proposals_dialog()

    async def _save_action(
        self,
        action: Action,
        edit: ActionEdit,
        steps: Sequence[StepEdit] | None,
        repeat: RepeatEdit | None = None,
        deadline: DeadlineChange | None = None,
    ) -> None:
        """The editor closes only once the save succeeds; otherwise it keeps the edits."""
        try:
            saved = await self.backend.save_action(
                action.public_id, action.revision, edit, steps, repeat, deadline
            )
        except ActionRepeatError as exc:
            if not self._closing:
                self.action_editor.keep_open(str(exc))  # Static: why the repeat can't be.
            return
        except _STALE as exc:
            if not self._closing:
                self.action_editor.keep_open(_EDITOR_STALE)
            await self._stale(exc)
            return
        except Exception:
            if not self._closing:
                self.action_editor.keep_open(_EDITOR_FAILED)
            raise  # _run logs it and reports the failure.
        self.action_editor.finish_saved()
        self._offer_undo()  # An edit has no undo; an older offer would refer to a past revision.
        self.status.setText(f"Saved: {saved.title}.")
        await self._refresh_views()

    # Calendar (ADR 0018). Saving and deleting use start(); reading a week doesn't, so the
    # page can move between weeks and open the editor while another operation runs. The
    # page shows local data only, so it never needs Gmail or an AI provider.

    async def _refresh_calendar(self) -> None:
        if (insights := self.insights_page.backend) is not None:
            insights.metrics.google_on = self._google_mode() == GOOGLE_ON
            self.insights_page.refresh()
        self._calendar_read += 1
        read = self._calendar_read
        first, last = self._calendar_bounds()
        try:
            shown = await self.backend.calendar_range(first, last, self.zone)
        except Exception as exc:
            if read == self._calendar_read:
                self._note_not_refreshed(exc)
            return
        if read != self._calendar_read:
            return  # A newer read, perhaps of another week, shows the page.
        self.calendar_panel.show_range(shown, self.zone, self._local_today())
        if self.workspace.current_page() == "calendar":
            self.workspace.header.title.setText(self.calendar_panel.heading.text())
        today = self._local_today()
        if shown.first_day <= today <= shown.last_day:
            calendar_events: tuple[CalendarEvent | GoogleEvent, ...] = (
                *shown.events,
                *shown.google_events,
            )
            count = sum(
                event.days(self.zone)[0] <= today <= event.days(self.zone)[1]
                for event in calendar_events
            )
            self.workspace.metrics["calendar"].set_metric(
                count, "No events today" if count == 0 else "Events on your calendar"
            )
        self._calendar_shown = shown
        self.calendar_panel.set_google(self._google_mode(), self._google_note(shown))
        self.calendar_panel.refresh_button.setVisible(
            self.workspace.current_page() == "calendar" and self._google_mode() == GOOGLE_ON
        )
        await self._refresh_day()
        # Last, so the page and what the window keeps of it move together, and Your day
        # never waits for it.
        await self._refresh_unscheduled(read)

    async def _refresh_day(self) -> None:
        """The Today page's "Your day", from local data; it keeps what it showed when it
        can't be read."""
        self._day_read += 1
        read = self._day_read
        now = self.now()
        day, zone = now.astimezone(self.zone).date(), self.zone
        if self.focus_panel.plan is not None and self.focus_panel.plan.day != day:
            # Midnight changes the view, never yesterday's durable selection.
            self.focus_panel.show_plan(DayPlan(day=day), zone, now)
            if self.focus_dialog.isVisible() and self._focus_day is None:
                self.focus_dialog.panel.show_plan(DayPlan(day=day), zone, now)
        try:
            summary = await self.backend.today_summary(day, zone, now)
        except Exception as exc:
            if read == self._day_read:
                self._note_not_refreshed(exc)
            return
        if (
            read == self._day_read
            and day == self._local_today()
            and zone == self.zone
            and not self._closing
        ):
            self.day_panel.show_summary(summary, self.zone)
            plan = summary.focus or DayPlan(day=summary.day)
            self.focus_panel.show_plan(plan, zone, now)
            self.focus_panel.show_overview(summary, zone)
            google_on = self._google_mode() == GOOGLE_ON
            (load,) = workload(summary.calendar, zone, now, google_on=google_on)
            self.focus_panel.show_capacity(today_text(load, now))
            if self.focus_dialog.isVisible() and self._focus_day is None:
                self.focus_dialog.panel.show_plan(plan, zone, now)
            if self.upcoming.isVisible():
                self._read_upcoming(self.upcoming.range.currentData())
            if self.weekly_review.isVisible() and self.weekly_review.week is not None:
                self._read_weekly_review(self.weekly_review.week)

    def _open_focus(self) -> None:
        if self._closing or self._dialog_open():
            return
        self.dialog_guard.show_dialog(self.focus_dialog)
        self.focus_dialog.panel.status.clear()
        self.focus_dialog.panel.status.hide()
        self._read_focus()

    def _schedule_focus(self, browsed: bool) -> None:
        """Schedule my focus (P5-3): Suggest time for the day whose focus is shown, with its
        open tasks chosen in focus order. ``browsed`` is the focus dialog's plan, which may be
        another day's; that dialog closes first, since one dialog is open at a time. Focus
        and task dates are not changed."""
        panel = self.focus_dialog.panel if browsed else self.focus_panel
        plan, today = panel.plan, self._local_today()
        if self._closing or plan is None:
            return
        if (block := schedule_block(plan, today)) is not None:
            panel.refuse_schedule(block, today)  # The day ended since the plan was shown.
            return
        demands = focus_demands([plan])
        if browsed:
            self.focus_dialog.reject()
        if self._dialog_open():
            return
        self.scheduling_dialog.open_range(plan.day, plan.day, plan.day, demands, today=today)
        self.dialog_guard.show_dialog(self.scheduling_dialog)

    def _invalidate_plan_transfer(self) -> None:
        self._plan_transfer = None
        self.focus_dialog.apply_transfer.setEnabled(False)
        self.focus_dialog.transfer_preview.clear()

    def _browse_focus_date(self, day: date | None) -> None:
        self._focus_day = day
        self._invalidate_plan_transfer()
        self._read_focus()

    def _preview_plan_transfer(self, move: bool, destination: date) -> None:
        source = self._focus_day or self._local_today()
        self._invalidate_plan_transfer()

        async def preview() -> None:
            try:
                shown = await self.backend.preview_plan_transfer(source, destination, move)
            except DayPlanConflictError as exc:
                self.focus_dialog.transfer_preview.setText(str(exc))
                return
            if (
                source != (self._focus_day or self._local_today())
                or destination != self.focus_dialog.destination.date().toPython()
            ):
                return
            self._plan_transfer = shown
            existing = {item.task_public_id for item in shown.destination.items}
            titles = [
                item.action.title
                for item in shown.source.items
                if item.action and item.task_public_id in shown.task_ids
            ]
            self.focus_dialog.transfer_preview.setText(
                f"{'Move' if move else 'Copy'} {len(shown.task_ids)} unfinished selections "
                f"from {source} to {destination}. "
                f"{len(shown.skipped_ids)} unavailable/completed skipped; "
                f"{sum(key in existing for key in shown.task_ids)} already selected. "
                "Task dates stay unchanged.\n" + "\n".join(titles)
            )
            self.focus_dialog.apply_transfer.setEnabled(True)

        self.draft_writes.run(preview)

    def _apply_plan_transfer(self) -> None:
        preview, self._plan_transfer = self._plan_transfer, None
        self.focus_dialog.apply_transfer.setEnabled(False)
        if preview is None:
            return

        async def apply() -> None:
            try:
                await self.backend.apply_plan_transfer(preview, self.zone)
            except DayPlanConflictError as exc:
                self.focus_dialog.transfer_preview.setText(str(exc))
            else:
                self.focus_dialog.transfer_preview.setText(
                    "Selection saved. Task dates stayed unchanged."
                )
            self._read_focus()

        self.draft_writes.run(apply)

    def _read_focus(self) -> None:
        if self._closing:
            return
        self._focus_plan_read += 1
        generation = self._focus_plan_read
        zone = self.zone

        async def read() -> None:
            await self._refresh_day()
            if generation != self._focus_plan_read or self._closing or zone != self.zone:
                return
            day = self._focus_day or self._local_today()
            self.focus_dialog.show_date(day, self._local_today())
            if self._focus_day is not None:
                shown = await self.backend.today_summary(day, self.zone, self.now())
                if (
                    day == self._focus_day
                    and not self._closing
                    and generation == self._focus_plan_read
                    and zone == self.zone
                ):
                    self.focus_dialog.panel.show_plan(
                        shown.focus or DayPlan(day=day), self.zone, self.now()
                    )
            if self.focus_dialog.isVisible() and not self._closing:
                self._search_focus(self.focus_dialog.query.text())

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _open_focus_agenda(self) -> None:
        self._navigate(CalendarRoute(day=self._local_today()))

    def _search_focus(self, text: str) -> None:
        if self._closing or not self.focus_dialog.isVisible():
            return
        self._focus_search_read += 1
        read_id = self._focus_search_read
        day, zone = self._focus_day or self._local_today(), self.zone

        async def read() -> None:
            try:
                actions = await self.backend.focus_candidates(day, text)
                if (
                    not self._closing
                    and self.focus_dialog.isVisible()
                    and read_id == self._focus_search_read
                    and text == self.focus_dialog.query.text()
                    and day == (self._focus_day or self._local_today())
                    and zone == self.zone
                ):
                    self.focus_dialog.show_candidates(actions)
            except Exception as exc:
                log_failure(exc)
                if read_id == self._focus_search_read and not self._closing:
                    self.focus_dialog.panel.status.setText(
                        "Task choices could not be loaded. Try again."
                    )
                    self.focus_dialog.panel.status.show()

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _add_captured_today(self, action: object) -> None:
        if isinstance(action, Action):
            plan = (
                self.focus_dialog.panel.plan
                if self.focus_dialog.isVisible()
                else self.focus_panel.plan
            )
            self._request_focus_change("select", action, plan or DayPlan(day=self._local_today()))

    def _open_focus_task(self, action: object) -> None:
        if isinstance(action, Action):
            self.focus_dialog.reject()
            view = (
                ActionFilter.COMPLETED
                if action.status is not ActionStatus.OPEN
                else ActionFilter.WAITING
                if action.ownership is ActionOwnership.WAITING_FOR
                else ActionFilter.OPEN
            )
            self._open_action(action.public_id, view)

    def _request_focus_change(self, operation: str, value: object, plan: object) -> None:
        if self._closing or not isinstance(plan, DayPlan):
            return
        if plan.day != (self._focus_day or self._local_today()) and plan.day != self._local_today():
            self._read_focus()
            self.status.setText("Today changed. Review the current plan and try again.")
            return
        if self._focus_task is not None and not self._focus_task.done():
            return
        self._invalidate_plan_transfer()
        for panel in (self.focus_panel, self.focus_dialog.panel):
            panel.set_busy(True)
        self.focus_dialog.add_button.setEnabled(False)
        self._focus_task = asyncio.get_running_loop().create_task(
            self._change_focus(operation, value, plan, self.zone)
        )

    async def _change_focus(
        self, operation: str, value: object, plan: DayPlan, zone: ZoneInfo
    ) -> None:
        try:
            if operation == "select" and isinstance(value, Action):
                await self.backend.select_day_task(plan.day, zone, value.public_id, plan.revision)
            elif operation == "remove" and isinstance(value, str):
                await self.backend.deselect_day_task(plan.day, value, plan.revision)
            elif (
                operation == "reorder"
                and isinstance(value, tuple)
                and all(isinstance(v, str) for v in value)
            ):
                await self.backend.reorder_day_tasks(plan.day, value, plan.revision)
            elif operation == "status" and isinstance(value, Action):
                if value.status is ActionStatus.OPEN:
                    await self._complete_action(value)
                elif value.status is ActionStatus.COMPLETED:
                    await self._reopen_action(value)
            else:
                return
            if not self._closing and operation != "status":
                self.focus_panel.status.setText("Focus saved. Task dates are unchanged.")
                self.focus_panel.status.hide()
                self.focus_dialog.panel.status.setText("Focus saved. Task dates are unchanged.")
                self.focus_dialog.panel.status.show()
                if self.capture_dialog.isVisible():
                    self.capture_dialog.status.setText("Task saved and added to My focus.")
        except DayPlanConflictError as exc:
            if not self._closing:
                self.focus_panel.status.setText(str(exc))
                self.focus_panel.status.show()
                self.focus_dialog.panel.status.setText(str(exc))
                self.focus_dialog.panel.status.show()
                if self.capture_dialog.isVisible():
                    self.capture_dialog.status.setText(str(exc))
        except Exception as exc:
            log_failure(exc)
            if not self._closing:
                message = (
                    "The change was not confirmed. "
                    "The plan was reloaded; review it before retrying."
                )
                self.focus_panel.status.setText(message)
                self.focus_panel.status.show()
                self.focus_dialog.panel.status.setText(message)
                self.focus_dialog.panel.status.show()
        finally:
            if not self._closing:
                await self._refresh_day()
                for panel in (self.focus_panel, self.focus_dialog.panel):
                    panel.set_busy(False)
                self.focus_dialog.add_button.setEnabled(bool(self.focus_dialog.candidates.count()))
                if self.focus_dialog.isVisible():
                    if self._focus_day is not None:
                        self._read_focus()
                    self._search_focus(self.focus_dialog.query.text())
            self._focus_task = None

    async def drain_focus(self) -> None:
        task = self._focus_task
        if task is not None:
            await asyncio.shield(task)

    def _open_day_action(self, public_id: str, waiting: bool) -> None:
        """Show an action from "Your day" on the Actions page (Waiting when someone else
        does it); see _open_action."""
        self._open_action(public_id, ActionFilter.WAITING if waiting else ActionFilter.OPEN)

    def _open_day_event(self, key: object) -> None:
        """Show an event from "Your day" on the Calendar page, in this week, selected."""
        if isinstance(key, tuple):
            # Signals carry untyped objects. Validate the identity before dispatch.
            try:
                route = CalendarRoute(day=self._local_today(), entry=key)
            except ValueError:
                return
            self._navigate(route)

    def _calendar_bounds(self) -> tuple[date, date]:
        """The days the Calendar page shows: a week (Week and List views), or the six weeks
        of the month's grid (Month view)."""
        today = self._local_today()
        if self.calendar_panel.view() is CalendarView.MONTH:
            return month_days(self._calendar_month or today)
        if self.calendar_panel.view() is CalendarView.DAY:
            day = self._calendar_day or today
            return day, day
        first = self._calendar_week or week_start(today)
        return first, first + timedelta(days=6)

    def _show_calendar_week(self, monday: date) -> None:
        """Show the week of ``monday`` from now on; this week's follows today, so the page
        moves on by itself when a new week starts."""
        self._calendar_week = None if monday == week_start(self._local_today()) else monday

    def _show_calendar_month(self, first: date) -> None:
        """Show the month of ``first`` (its 1st) from now on; this month's follows today."""
        self._calendar_month = None if first == month_start(self._local_today()) else first

    def _show_calendar_day(self, day: date) -> None:
        """Show ``day``: itself in the Day view, its week in the Week and List views and its
        month in the Month view."""
        self._show_calendar_week(week_start(day))
        self._show_calendar_month(month_start(day))
        self._calendar_day = None if day == self._local_today() else day

    def _request_calendar_day(self, day: object) -> None:
        if isinstance(day, date):
            self._show_calendar_day(day)
            self._read_calendar(sync=True)

    def _request_calendar_week(self, first_day: object) -> None:
        if isinstance(first_day, date):
            self._show_calendar_week(first_day)
            self._read_calendar(sync=True)

    def _request_calendar_month(self, first: object) -> None:
        if isinstance(first, date):
            self._show_calendar_month(month_start(first))
            self._read_calendar(sync=True)

    def _request_calendar_view(self, view: object, keep: object = True) -> None:
        """The view switched: show it around the day in focus, and, with ``keep`` (the
        owner chose it with the tabs, not through "+N more"), keep it on this device."""
        chosen = CalendarView(str(view))
        self._show_calendar_day(self._calendar_focus())
        if keep is True and self.appearance.calendar_view is not chosen:
            self._save_appearance(self.appearance.model_copy(update={"calendar_view": chosen}))
        self._read_calendar(sync=True)

    def _calendar_focus(self) -> date:
        """The Calendar page's day in focus; the owner's today before it shows any days."""
        return self.calendar_panel.focus_day() or self._local_today()

    def _read_calendar(
        self,
        *,
        sync: bool = False,
        select: tuple[str, ...] | None = None,
        day: date | None = None,
    ) -> None:
        """Read the week shown beside any running operation; then select the entry
        ``select`` (calendar_view.entry_key) on ``day``, when given; then, with ``sync``,
        read Google Calendar for it when that is due and nothing else is running."""
        if self._closing:
            return

        stamp = self._navigation_stamp()

        async def read() -> None:
            await self._refresh_calendar()
            if not self._navigation_current(stamp):
                return
            if select is not None:
                self.calendar_panel.select_entry(select, day)
            if sync and self._calendar_sync_due():
                self._start_calendar_sync()

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    async def drain_calendar_reads(self) -> None:
        """Wait for the reads of the week in progress."""
        while pending := [task for task in self._calendar_reads if not task.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    def _start_calendar_sync(self) -> bool:
        async def sync() -> None:
            await self._sync_calendar(quiet=True)

        return self.start(self._calendar_work(sync), cancelled=_CALENDAR_CANCELLED)

    def _calendar_work(
        self, operation: Callable[[], Awaitable[None]]
    ) -> Callable[[], Awaitable[None]]:
        """``operation``, which Cancel and quitting can stop: the cache keeps each calendar
        a stopped sync finished, so the page is read again to show them."""

        async def work() -> None:
            try:
                await operation()
            except asyncio.CancelledError:
                self._read_calendar()
                raise

        return work

    def _preview_google_event(self, value: object) -> None:
        if isinstance(value, (CalendarEvent, GoogleEvent)):
            self.google_event_dialog.show_event(value, self.zone, self._local_today())
            self.dialog_guard.show_dialog(self.google_event_dialog)

    def _request_event(self, kind: str, value: object) -> None:
        if kind == NEW_EVENT and isinstance(value, date):
            self.event_editor.edit_new(value, self.now(), self.zone)
            self.dialog_guard.show_dialog(self.event_editor)
        elif kind == OPEN_GOOGLE and isinstance(value, GoogleEvent):
            self._open_calendar_link(value)
        elif isinstance(value, CalendarEvent):
            event = value
            if kind == OPEN_EVENT:
                self.event_editor.edit_event(event, self.zone)
                self.dialog_guard.show_dialog(self.event_editor)
            elif kind == DELETE_EVENT:
                started = self.start(lambda: self._delete_event(event), cancellable=False)
                if not started and not self._closing:
                    self.status.setText(_BUSY)

    # The command palette (Ctrl+K). A search reads local records beside any running
    # operation, like the calendar's reads; what it opens goes through the usual paths.

    def _request_capture(self) -> None:
        if self._closing:
            return
        if self.capture_dialog.isVisible():
            self.capture_dialog.raise_()
            return
        if self._dialog_open():
            return
        self.capture_dialog.open_fresh()
        self.dialog_guard.show_dialog(self.capture_dialog)

    def _request_capture_save(self, value: object) -> None:
        if not isinstance(value, CaptureRequest) or self._closing:
            return
        if self._capture_task is not None and not self._capture_task.done():
            return
        # Owner writes have their own session/lifecycle and do not wait for network work.
        self._capture_task = asyncio.get_running_loop().create_task(self._save_capture(value))

    async def _save_capture(self, request: CaptureRequest) -> None:
        try:
            try:
                saved = await self.backend.capture(request)
            except (ActionCreateConflictError, NoteCreateConflictError) as exc:
                if not self._closing:
                    self.capture_dialog.failed(str(exc))  # These errors have static messages.
                return
            except Exception as exc:
                log_failure(exc)
                if not self._closing:
                    self.capture_dialog.failed(
                        "Save was not confirmed. Your input is kept; retry the same capture safely."
                    )
                return
            if self._closing:
                return
            # View refresh failure must never turn a confirmed save into an uncertain one.
            try:
                if isinstance(saved, Action):
                    await self._refresh_actions()
                else:
                    await self._refresh_drafts()
            except Exception as exc:
                log_failure(exc)
            if not self._closing:
                self.capture_dialog.saved(saved)
        finally:
            self._capture_task = None

    async def drain_capture(self) -> None:
        task = self._capture_task
        if task is not None:
            await asyncio.shield(task)

    def _open_captured(self, saved: object) -> None:
        if isinstance(saved, Action):
            self.capture_dialog.force_close()
            self._open_action(saved.public_id, ActionFilter.OPEN)
        elif isinstance(saved, Draft):
            self.capture_dialog.force_close()
            self._navigate(WritingRoute(public_id=saved.public_id, draft_kind=saved.kind))

    def _open_palette(self) -> None:
        if self._closing or self._dialog_open():
            return
        self.command_palette.open_fresh(self.zone, self._local_today())
        self.dialog_guard.show_dialog(self.command_palette)

    def _cancel_search(self) -> None:
        if self._palette_read is not None:
            self._palette_read.cancel()
            self._palette_read = None

    def _search(self, text: str) -> None:
        self._cancel_search()
        if self._closing:
            return
        self._search_read += 1
        read = self._search_read
        email = self._account_email
        related = self.command_palette.related.isChecked() and email is not None

        def current() -> bool:
            return (
                read == self._search_read
                and email == self._account_email
                and not self._closing
                and asyncio.current_task() is self._palette_read
            )

        async def search() -> None:
            try:
                results = await self.backend.search(text, email, related=related)
            except Exception as exc:
                if current():
                    log_failure(exc)
                    self.command_palette.show_failure(text)
                return
            if current():
                self._search_account = email
                self.command_palette.show_results(text, results)

        task = asyncio.get_running_loop().create_task(search())
        self._palette_read = task
        # Shutdown cancels and waits for these reads before it closes the database.
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _run_command(self, key: str) -> None:
        kind, _, page = key.partition(":")
        if key == "capture":
            self._request_capture()
        elif kind == "page":
            self._request_page(page)
        elif kind == "mail" and page == "current":
            self._navigate(MailRoute(view="current"))
        elif key == "new:task":
            self._request_new_task()
        elif key == "new:event":
            self._show_page("calendar")
            self._request_event(NEW_EVENT, self._local_today())
        elif key == "new:note":
            self._show_page("notes")
            self._request_draft(NEW_DRAFT, DraftKind.NOTE)
        elif kind == "review":
            self._open_weekly_review()
            if page == "last" and self.weekly_review.isVisible():
                today = self._local_today()
                self.weekly_review.request(week_start(today) - timedelta(days=7), today)
        else:
            button = {
                "sync": self.generate_button,
                "saved_mail": self.cached_button,
                "data": self.data_button,
                "settings": self.settings_button,
            }.get(key)
            if button is not None:
                button.click()  # A disabled button does nothing, as it would when clicked.

    def _open_hit(self, hit: object) -> None:
        """Open a search hit where it lives: an action on Actions, writing in its editor,
        an event in its week of the Calendar page, mail on the Inbox page (or in Gmail when
        it has left the Inbox)."""
        if not isinstance(hit, SearchHit):
            return
        if hit.kind is SearchKind.BRIEF and hit.account_email != self._account_email:
            self.status.setText("The mail account changed. Search again to open this brief.")
            return
        route = search_route(hit, self.zone, self._search_account)
        if route is None:
            return
        if hit.kind not in (SearchKind.BRIEF, SearchKind.MAIL):
            self._navigate(route)
            return
        stamp = self._navigation_stamp()
        read = self._search_read

        async def recheck() -> None:
            try:
                valid = await self.backend.current_search_hit(hit)
            except Exception as exc:
                log_failure(exc)
                valid = False
            if not self._navigation_current(stamp) or read != self._search_read:
                return
            if valid:
                self._navigate(route)
            else:
                self.status.setText("Saved mail changed. Search again to open this result.")

        task = asyncio.get_running_loop().create_task(recheck())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _start_or_busy(self, operation: Callable[[], Awaitable[None]]) -> None:
        if self._closing or self.start(operation, cancellable=False):
            return

        # Canonical local opens have their own lifecycle while mail owns the foreground.
        async def read() -> None:
            try:
                await operation()
            except Exception as exc:
                log_failure(exc)
                if not self._closing:
                    self.status.setText("Could not open that saved record. Try again.")

        task = asyncio.get_running_loop().create_task(read())
        self._draft_reads.add(task)
        task.add_done_callback(self._draft_reads.discard)

    def _open_action(self, public_id: str, view: ActionFilter) -> None:
        self._navigate(TaskRoute(public_id=public_id, view=view))

    def _show_action_route(self, public_id: str, view: ActionFilter) -> None:
        """Show an action selected in ``view``; when a project or area filter (or the
        completed list's cap) hides it, show every task first."""
        self._show_page("actions")
        self.actions_panel.show_view(view)
        self.workspace.sidebar.set_current(self._sidebar_key())
        self.actions_panel.select_action(public_id)
        selected = self.actions_panel.selected()
        if selected is not None and selected.public_id == public_id:
            self.actions_panel.search.clear()
            return

        stamp = self._navigation_stamp()

        async def unfiltered() -> None:
            try:
                action = await self.backend.get_action(public_id)
            except ActionNotFoundError:
                if self._navigation_current(stamp):
                    self.status.setText("That task is no longer available. Choose another task.")
                return
            if not self._navigation_current(stamp):
                return
            filtered = self.actions_panel.grouping()[0] != "all"
            self.actions_panel.clear_group()
            await self._refresh_actions()
            if not self._navigation_current(stamp):
                return
            actual_view = (
                ActionFilter.COMPLETED
                if action.status is not ActionStatus.OPEN
                else ActionFilter.WAITING
                if action.ownership is ActionOwnership.WAITING_FOR
                else ActionFilter.OPEN
            )
            self.actions_panel.reveal_action(action, actual_view)
            self.workspace.sidebar.set_current(self._sidebar_key())
            self.status.setText(
                "Showing the task. Project, tag and person filters reset to All tasks."
                if filtered
                else "Showing the requested task."
            )

        self._start_or_busy(unfiltered)

    async def _open_draft_by_id(self, public_id: str, stamp: NavigationStamp | None = None) -> None:
        stamp = self._navigation_stamp() if stamp is None else stamp
        await self.draft_writes.drain()
        if not self._navigation_current(stamp):
            return
        editor = self.draft_editor
        editor.set_switching(True)
        try:
            if not await self._save_inline_draft():
                return
            if not self._navigation_current(stamp):
                return
            draft = await self._unless_stale(self.backend.get_draft(public_id))
            if draft is _GONE or not self._navigation_current(stamp):
                return
            self.drafts_panel.set_task_context(None)
            self._show_page("notes" if draft.kind is DraftKind.NOTE else "drafts")
            self._edit_draft(draft)
        finally:
            editor.set_switching(False)

    def _open_event_hit(self, hit: SearchHit) -> None:
        route = search_route(hit, self.zone, self._account_email)
        if isinstance(route, CalendarRoute):
            self._navigate(route)

    async def _open_mail(
        self, message_id: str, link: str | None, stamp: NavigationStamp | None = None
    ) -> None:
        """The Inbox page holding the message, with it selected; Gmail when the cached
        Inbox no longer has it."""
        stamp = self._navigation_stamp() if stamp is None else stamp
        if not self._navigation_current(stamp):
            return
        email = stamp.account_email
        if email is None:
            return
        position = await self.backend.inbox_position(email, message_id)
        if not self._navigation_current(stamp):
            return
        if position is None:
            if link is not None:
                self._open_source(link)
            return
        page = await self.backend.inbox_messages(
            email, position - position % INBOX_PAGE_SIZE, cached_page=True
        )
        if not self._navigation_current(stamp):
            return
        self._show_page("inbox")
        self.inbox_panel.zone = self.zone
        self.inbox_panel.show_page(page, select=message_id)

    def _request_save_event(self, edit: object) -> None:
        if not isinstance(edit, EventEdit):
            return
        chosen = edit
        started = self.start(lambda: self._save_event(chosen), cancellable=False)
        if not started and not self._closing:
            self.event_editor.keep_open(_BUSY)

    async def _save_event(self, edit: EventEdit) -> None:
        """The editor closes only once the save succeeds; otherwise it keeps the edits."""
        editing = self.event_editor.editing()
        try:
            if editing is None:
                saved = await self.backend.create_event(edit)
            else:
                saved = await self.backend.save_event(editing.public_id, editing.revision, edit)
        except _STALE as exc:
            if not self._closing:
                self.event_editor.keep_open(_EVENT_STALE)
            await self._stale(exc)
            return
        except Exception:
            if not self._closing:
                self.event_editor.keep_open(_EDITOR_FAILED)
            raise  # _run logs it and reports the failure.
        self.event_editor.finish_saved()
        self._offer_undo()  # An edit has no undo; an older offer would refer to a past revision.
        self._show_calendar_day(saved.days(self.zone)[0])  # Show where it went.
        self.status.setText(f"Saved: {saved.title}.")
        await self._refresh_views()
        self.calendar_panel.select_event(saved.public_id)

    async def _delete_event(self, event: CalendarEvent) -> None:
        if (
            await self._unless_stale(self.backend.delete_event(event.public_id, event.revision))
            is _GONE
        ):
            return
        public_id = event.public_id

        async def undo() -> None:
            await self.backend.restore_event(public_id)

        self._offer_undo("Undo delete", undo)
        self.status.setText(f"Deleted: {event.title}.")
        await self._refresh_views()

    # Work blocks (ADR 0028): time the owner sets aside for a task. Saving one never changes
    # the task, and its warnings (overlaps, ending after the deadline) never stop a save.

    def _open_scheduling(self) -> None:
        if self._closing or self._dialog_open():
            return
        today = self._local_today()
        day = self.calendar_panel.focus_day() or today
        self.scheduling_dialog.open_range(day, day + timedelta(days=6), day, today=today)
        self.dialog_guard.show_dialog(self.scheduling_dialog)

    def _scheduling_changed(self) -> None:
        self.start(self._reload_after_planning, cancellable=False)

    async def _reload_after_planning(self) -> None:
        await self._refresh_views()
        await self._refresh_calendar()

    def _request_block(self, kind: str, value: object) -> None:
        if self._closing:
            return
        if kind == NEW_BLOCK and isinstance(value, date):
            self._block_day = value
            self.dialog_guard.show_dialog(self.block_picker)
            self.block_picker.open_fresh()
        elif kind == OPEN_BLOCK and isinstance(value, ScheduledBlock):
            self.block_editor.edit_block(value, self.zone)
            self.dialog_guard.show_dialog(self.block_editor)
        elif kind == MOVE_BLOCK and isinstance(value, tuple) and len(value) == 4:
            block, days, minutes, resize = value
            if (
                isinstance(block, ScheduledBlock)
                and isinstance(days, int)
                and isinstance(minutes, int)
            ):
                self._request_block_change(block, days, minutes, resize=bool(resize))
        elif kind == UNSCHEDULE_BLOCK and isinstance(value, ScheduledBlock):
            chosen = value
            started = self.start(lambda: self._unschedule_block(chosen), cancellable=False)
            if not started and not self._closing:
                self.status.setText(_BUSY)

    def _search_block_tasks(self, text: str) -> None:
        """Open tasks only, for Schedule task."""
        self._read_task_choices(text, self.block_picker, self.backend.open_task_choices)

    def _open_new_block(self, public_id: str, day: date | None) -> None:
        """Read the task, then open the editor for new time for it on ``day`` (today when
        None), as long as the task has been read: its estimate and blocks make the length."""
        if self._closing:
            return
        on = day or self._local_today()
        self._block_open_read += 1
        read_id = self._block_open_read

        async def read() -> None:
            try:
                action = await self.backend.get_action(public_id)
            except Exception as exc:
                log_failure(exc)
                if read_id == self._block_open_read and not self._closing:
                    self.status.setText(_TASK_UNREADABLE)
                return
            if self._closing or read_id != self._block_open_read:
                return  # A later Schedule asked for another task.
            if self._dialog_open() or self.block_editor.isVisible():
                # Something opened meanwhile: never cover it, or replace what the editor holds.
                self.status.setText("Close the open panel, then schedule the task again.")
                return
            if action.status is not ActionStatus.OPEN:
                self.status.setText("Only an open task can be scheduled. Reopen it first.")
                return
            # As the tasks to schedule count it (ADR 0029): blocks from today on, since an
            # earlier block is never work done.
            since = local_moment(self._local_today(), 0, self.zone)
            upcoming = [block for block in action.blocks if block.ends_at_utc > since]
            scheduled = scheduled_time(upcoming).total_minutes
            minutes = suggested_minutes(action.estimate_minutes, scheduled)
            start = suggested_start(on, self.now(), self.zone)
            self.block_editor.edit_new(action.public_id, action.title, start, minutes, self.zone)
            self.dialog_guard.show_dialog(self.block_editor)

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _request_block_lock(self, locked: bool) -> None:
        async def change() -> None:
            block = self.block_editor.editing()
            if block is None:
                return
            try:
                await self.backend.lock_block(block.public_id, block.block.revision, locked)
            except Exception:
                self.block_editor.keep_open(
                    "The lock could not be saved. Reload this block before retrying."
                )
                raise
            self.block_editor.finish_saved()
            await self._refresh_views()
            await self._refresh_calendar()

        if not self.start(change, cancellable=False):
            self.block_editor.keep_open(_BUSY)

    def _request_save_block(self, value: object) -> None:
        if not isinstance(value, BlockTime):
            return
        chosen = value
        started = self.start(lambda: self._save_block(chosen), cancellable=False)
        if not started and not self._closing:
            self.block_editor.keep_open(_BUSY)

    async def _save_block(self, time: BlockTime) -> None:
        """The editor closes only once the save succeeds; otherwise it keeps the time."""
        editing = self.block_editor.editing()
        title = self.block_editor.task_title()
        try:
            command = getattr(self.backend, "block_command", None)
            if command is not None:
                result = await command(
                    self.block_editor.command_id,
                    "schedule" if editing is None else "move",
                    self.block_editor.task_id() if editing is None else editing.public_id,
                    revision=None if editing is None else editing.block.revision,
                    time=time,
                )
                assert isinstance(result, BlockSaved)
                saved = result
            elif editing is None:
                saved = await self.backend.schedule_block(self.block_editor.task_id(), time)
            else:
                saved = await self.backend.move_block(
                    editing.public_id, editing.block.revision, time
                )
        except BlockConflictError as exc:
            log_failure(exc)
            if not self._closing:
                self.block_editor.keep_open(str(exc))  # Static: it names no task.
            return
        except BlockNotFoundError as exc:
            if not self._closing:
                self.block_editor.keep_open(_BLOCK_STALE)
            await self._stale(exc)
            return
        except Exception:
            if not self._closing:
                self.block_editor.keep_open(
                    "Save could not be confirmed. Retry sends the same command.", uncertain=True
                )
            raise  # _run logs it and reports the failure.
        self.block_editor.finish_saved()
        if editing is None:
            await self._show_scheduled(saved, title)
            return
        self._offer_move_undo(saved, "Undo move")
        await self._show_saved_block(saved, block_status("Moved", title, saved))

    def _request_block_change(
        self, block: ScheduledBlock, days: int, minutes: int, *, resize: bool
    ) -> None:
        """A drag or a key in the week grid: the block's new time along the clock, saved as
        one move; a length outside 5 minutes to 12 hours is refused here, saying why, as is
        a done task's block, which stays where it is until the task is reopened."""
        if not block.open:
            self.status.setText(_BLOCK_DONE)
            return
        try:
            if resize:
                start, end = stretched(block, self.zone, minutes)
            else:
                start, end = shifted(block, self.zone, days=days, minutes=minutes)
            time = BlockTime(starts_at_utc=start, ends_at_utc=end, time_zone=self.zone.key)
        except ValueError:
            self.status.setText(BLOCK_LENGTH)
            return
        label = "Undo resize" if resize else "Undo move"
        started = self.start(lambda: self._move_block(block, time, label), cancellable=False)
        if not started and not self._closing:
            self.status.setText(_BUSY)

    async def _move_block(self, block: ScheduledBlock, time: BlockTime, label: str) -> None:
        try:
            saved = await self.backend.move_block(block.public_id, block.block.revision, time)
        except BlockConflictError as exc:
            log_failure(exc)
            self.status.setText(str(exc))  # Static: it names no task.
            await self._refresh_views()
            return
        except BlockNotFoundError as exc:
            await self._stale(exc)
            return
        self._offer_move_undo(saved, label)
        verb = "Resized" if label == "Undo resize" else "Moved"
        await self._show_saved_block(saved, block_status(verb, block.title, saved))

    def _offer_move_undo(self, saved: BlockSaved, label: str) -> None:
        """Offer to put a moved block back. Moves of one block in a row, with nothing else
        offered between them, undo together: back to where the first one began."""
        assert saved.previous is not None
        public_id, revision = saved.block.public_id, saved.block.revision
        previous = saved.previous
        last = self._block_move
        if last is not None and last[0] == public_id and last[1] == revision - 1:
            previous = last[2]

        async def undo() -> None:
            await self.backend.undo_block_move(public_id, revision, previous)

        self._offer_undo(label, undo)
        self._block_move = (public_id, revision, previous)

    # Working hours and the tasks to schedule (ADR 0029): local only, and a block made from
    # the panel never changes its task.

    async def _refresh_unscheduled(self, read: int) -> None:
        """The tasks to schedule, read with the calendar in the views that show them (Day
        and Week); a failure keeps what was shown."""
        if not has_hours(self.calendar_panel.view()):
            return
        today = self._local_today()
        try:
            found = await self.backend.unscheduled_tasks(today, self.zone)
        except Exception as exc:
            if read == self._calendar_read:
                self._note_not_refreshed(exc)
            return
        if read == self._calendar_read and not self._closing:
            self.calendar_panel.show_unscheduled(found, today)

    def _calendar_tasks_toggled(self, shown: bool) -> None:
        if self.appearance.calendar_tasks is not shown:
            self._save_appearance(self.appearance.model_copy(update={"calendar_tasks": shown}))

    def _request_working_hours(self) -> None:
        """Read the hours afresh, then open the editor on them."""
        if self._closing:
            return

        async def read() -> None:
            try:
                hours = await self.backend.working_hours()
            except Exception as exc:
                log_failure(exc)
                if not self._closing:
                    self.status.setText(_HOURS_UNREADABLE)
                return
            if self._closing:
                return
            if (
                self._dialog_open()
                or self.hours_editor.isVisible()
                or self.scheduling_dialog.isVisible()
            ):
                self.status.setText("Close the open panel, then open Working hours again.")
                return
            self.hours_editor.edit_hours(hours)
            self.dialog_guard.show_dialog(self.hours_editor)

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _request_save_hours(self, edit: object) -> None:
        if not isinstance(edit, HoursEdit):
            return
        chosen = edit
        started = self.start(lambda: self._save_hours(chosen), cancellable=False)
        if not started and not self._closing:
            self.hours_editor.keep_open(_BUSY)

    async def _save_hours(self, edit: HoursEdit) -> None:
        """The editor closes only once the save succeeds; otherwise it keeps the hours."""
        try:
            saved = await self.backend.save_working_hours(edit, self.hours_editor.revision())
        except HoursConflictError as exc:
            if not self._closing:
                self.hours_editor.keep_open(str(exc))
            return
        except Exception:
            if not self._closing:
                self.hours_editor.keep_open(_EDITOR_FAILED)
            raise
        self.hours_editor.finish_saved()
        self.status.setText("Working hours saved." if saved.is_set else "Working hours cleared.")
        await self._refresh_views()

    def _schedule_task(self, task: object) -> None:
        """Return on a task to schedule: the block editor, at the next free time from the
        day in focus (now, on today) for the task's suggested length."""
        if self._closing or not isinstance(task, UnscheduledTask):
            return
        chosen = task
        self._block_open_read += 1
        read_id = self._block_open_read

        async def read() -> None:
            now = self.now()
            focus = self._calendar_focus()
            after = max(now, local_moment(focus, 0, self.zone))
            try:
                start = await self.backend.next_free(after, chosen.suggested_minutes, self.zone)
            except Exception as exc:
                log_failure(exc)
                start = None
            if self._closing or read_id != self._block_open_read:
                return
            if self._dialog_open() or self.block_editor.isVisible():
                self.status.setText("Close the open panel, then schedule the task again.")
                return
            found = start is not None
            if start is None:
                start = suggested_start(focus, now, self.zone)
            self.block_editor.edit_new(
                chosen.action_public_id, chosen.title, start, chosen.suggested_minutes, self.zone
            )
            self.dialog_guard.show_dialog(self.block_editor)
            hours = self._calendar_shown.hours if self._calendar_shown is not None else None
            if not found and hours is not None and hours.is_set:
                self.block_editor.status.setText(_NO_FREE_TIME)

        task_read = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task_read)
        task_read.add_done_callback(self._calendar_reads.discard)

    def _place_task(self, task: object, day: object, minute: object) -> None:
        """A task dropped on the hours: a block of its suggested length from there, ending
        at midnight at the latest, as the grid showed it while it was dragged."""
        if (
            self._closing
            or not isinstance(task, UnscheduledTask)
            or not isinstance(day, date)
            or not isinstance(minute, int)
        ):
            return
        start = local_moment(day, minute, self.zone)
        end = min(
            start + timedelta(minutes=task.suggested_minutes),
            local_moment(day, DAY_MINUTES, self.zone),
        )
        try:
            time = BlockTime(starts_at_utc=start, ends_at_utc=end, time_zone=self.zone.key)
        except ValueError:
            self.status.setText(BLOCK_LENGTH)
            return
        chosen = task
        started = self.start(lambda: self._place_block(chosen, time), cancellable=False)
        if not started and not self._closing:
            self.status.setText(_BUSY)

    async def _place_block(self, task: UnscheduledTask, time: BlockTime) -> None:
        try:
            saved = await self.backend.schedule_block(task.action_public_id, time)
        except BlockConflictError as exc:
            log_failure(exc)
            self.status.setText(str(exc))  # Static: it names no task.
            await self._refresh_views()
            return
        except BlockNotFoundError as exc:
            await self._stale(exc)
            return
        await self._show_scheduled(saved, task.title)

    async def _show_scheduled(self, saved: BlockSaved, title: str) -> None:
        """A new block: offer to unschedule it, then show it."""
        public_id, revision = saved.block.public_id, saved.block.revision

        async def undo() -> None:
            await self.backend.unschedule_block(public_id, revision)

        self._offer_undo("Undo schedule", undo)
        await self._show_saved_block(saved, block_status("Scheduled", title, saved))

    async def _show_saved_block(self, saved: BlockSaved, status: str) -> None:
        """Say what was saved, show the block's week and select it."""
        self.status.setText(status)
        day = saved.block.days(self.zone)[0]
        self._show_calendar_day(day)
        await self._refresh_views()
        self.calendar_panel.select_entry(("block", saved.block.public_id), day)

    async def _unschedule_block(self, block: ScheduledBlock) -> None:
        gone = await self._unless_stale(
            self.backend.unschedule_block(block.public_id, block.block.revision)
        )
        if gone is _GONE:
            return
        public_id = block.public_id

        async def undo() -> None:
            await self.backend.restore_block(public_id)

        self._offer_undo("Undo unschedule", undo)
        self.status.setText(f"Unscheduled: {block.title}.")
        await self._refresh_views()

    def _request_unschedule_from_editor(self) -> None:
        block = self.block_editor.editing()
        if block is None:
            return
        chosen = block
        started = self.start(lambda: self._unschedule_from_editor(chosen), cancellable=False)
        if not started and not self._closing:
            self.block_editor.keep_open(_BUSY)

    async def _unschedule_from_editor(self, block: ScheduledBlock) -> None:
        try:
            await self.backend.unschedule_block(block.public_id, block.block.revision)
        except (BlockConflictError, BlockNotFoundError) as exc:
            if not self._closing:
                self.block_editor.keep_open(_BLOCK_STALE)
            await self._stale(exc)
            return
        except Exception:
            if not self._closing:
                self.block_editor.keep_open(_EDITOR_FAILED)
            raise
        self.block_editor.finish_saved()
        public_id = block.public_id

        async def undo() -> None:
            await self.backend.restore_block(public_id)

        self._offer_undo("Undo unschedule", undo)
        self.status.setText(f"Unscheduled: {block.title}.")
        await self._refresh_views()

    # Google Calendar (ADR 0018, phase 2): read-only. Its failures are handled here, never
    # by _run, whose sign-in handling belongs to Gmail: a calendar problem must never show
    # Gmail as disconnected.

    async def _load_calendar_access(self) -> None:
        try:
            self._calendar_allowed = await self.backend.calendar_allowed()
        except Exception as exc:
            log_failure(exc)
            self._calendar_allowed = None

    def _google_mode(self) -> str:
        if self._account_email is None:
            return GOOGLE_OFF
        return GOOGLE_ASK if self._calendar_allowed is False else GOOGLE_ON

    def _google_note(self, shown: CalendarRange) -> str:
        account = self._account_email
        if account is None:
            return _CALENDAR_NOT_CONNECTED
        if self._calendar_allowed is False:
            return _CALENDAR_ASK
        coverage = shown.google_coverage
        if coverage is None:
            return f"Google Calendar: {account} · not loaded yet"
        if not coverage.covers(shown.first_day, shown.last_day):
            week = shown.last_day - shown.first_day < timedelta(days=7)  # Else a month's grid.
            days = "this week isn't" if week else "these six weeks aren't"
            return f"Google Calendar: {account} · {days} loaded yet"
        today = self._local_today()
        synced = coverage.synced_at_utc.astimezone(self.zone)
        when = (
            f"{synced:%H:%M}"
            if synced.date() == today
            else moment_text(coverage.synced_at_utc, self.zone, today=today)
        )
        return f"Google Calendar: {account} · updated {when}"

    def _calendar_sync_due(self) -> bool:
        shown = self._calendar_shown
        return (
            self._calendar_allowed is True
            and shown is not None
            and needs_sync(
                shown.google_checked_coverage or shown.google_coverage,
                shown.first_day,
                shown.last_day,
                self.now(),
                self.zone,
            )
        )

    def _request_google(self, kind: str) -> None:
        async def refresh() -> None:
            await self._sync_calendar(quiet=False)

        if kind == ALLOW_CALENDAR:
            operation: Callable[[], Awaitable[None]] = self._allow_calendar
            cancelled = _CALENDAR_ALLOW_CANCELLED
        elif kind == REFRESH_CALENDAR:
            operation, cancelled = refresh, _CALENDAR_CANCELLED
        else:
            return
        started = self.start(self._calendar_work(operation), cancelled=cancelled)
        if not started and not self._closing:
            self.status.setText(_BUSY)

    def _calendar_failed(self, exc: Exception, *, quiet: bool = False) -> None:
        """Say what went wrong in fixed words; a quiet sync adds it to what the line says."""
        log_failure(exc)
        if isinstance(exc, CalendarNotAllowedError):
            self._calendar_allowed = False
            message = _CALENDAR_ASK
        elif isinstance(exc, ProviderPermissionError):
            message = str(exc)  # Static guidance by contract.
        elif isinstance(exc, ConfigurationError):
            message = configuration_guidance(exc)
        elif isinstance(exc, ProviderRateLimitError):
            message = _CALENDAR_BUSY
        else:
            message = _CALENDAR_UNREACHABLE
        self.status.setText(f"{self.status.text()} {message}" if quiet else message)

    async def _allow_calendar(self) -> None:
        """Ask Google, in the browser, to add Calendar to the one Google sign-in."""
        self.status.setText(_CALENDAR_ALLOWING)
        try:
            allowed = await self.backend.allow_calendar()
        except asyncio.CancelledError:
            raise
        except AuthenticationRequiredError as exc:
            # Cancelled, timed out or another account in the browser. Asking again never
            # touches the saved sign-in, so Gmail stays connected.
            log_failure(exc)
            self.status.setText(_CALENDAR_ALLOW_STOPPED)
            await self._refresh_calendar()
            return
        except Exception as exc:
            self._calendar_failed(exc)
            await self._refresh_calendar()
            return
        self._calendar_allowed = allowed
        if not allowed:
            self.status.setText(_CALENDAR_NOT_GRANTED)
            await self._refresh_calendar()
            return
        await self._sync_calendar(quiet=False)

    async def _sync_calendar(self, *, quiet: bool) -> None:
        """Read Google Calendar around the week shown; a quiet sync speaks only of trouble."""
        around = self._calendar_bounds()[0]
        try:
            result = await self.backend.sync_calendar(around, self.zone)
        except (asyncio.CancelledError, AuthenticationRequiredError):
            raise  # A sign-in problem is the one Google sign-in's: _run reports it.
        except Exception as exc:
            self._calendar_failed(exc, quiet=quiet)
        else:
            if result.stopped_code == "AUTH_REQUIRED":
                # Google rejected the one sign-in partway through: _run reports it as Gmail's.
                await self._refresh_calendar()
                raise AuthenticationRequiredError("Google rejected the sign-in.")
            if not quiet:
                self.status.setText(calendar_sync_text(result))
            elif result.failed or result.stopped_code:
                self.status.setText(f"{self.status.text()} {calendar_sync_text(result)}")
        await self._refresh_calendar()

    # Plan with AI (ADR 0018, phase 3b). Preparing and asking use start(); the dialog's
    # Cancel stops the request itself, like AI drafting's.

    def _request_planning(self) -> None:
        """Open the dialog; preparing and asking wait their turn through start()."""
        self._planning_plan = None
        self._planning_request += 1
        self.planning_dialog.start_new(google_available=self._calendar_allowed is True)
        self.dialog_guard.show_dialog(self.planning_dialog)

    def _request_planning_preview(self, options: object) -> None:
        if isinstance(options, PlanningOptions):
            chosen = options
            started = self.start(lambda: self._prepare_planning(chosen), cancelled=_PLAN_CANCELLED)
            if not started:
                self.planning_dialog.show_problem(_BUSY)

    def _planning_google_due(self, options: PlanningOptions, first: date) -> bool:
        """Whether Google's saved copy misses any of the four weeks, or is old, when its
        times are to be sent."""
        shown = self._calendar_shown
        return (
            PlanningPart.GOOGLE_BUSY in options.parts
            and self._calendar_allowed is True
            and needs_sync(
                None if shown is None else shown.google_coverage,
                first,
                first + timedelta(days=PLANNING_DAYS - 1),
                self.now(),
            )
        )

    def _planning_first(self) -> date:
        """The Monday Plan with AI starts on: the week shown, or in the Month view the week
        of the day in focus."""
        if self.calendar_panel.view() is CalendarView.MONTH:
            return week_start(self._calendar_focus())
        return self._calendar_week or week_start(self._local_today())

    async def _prepare_planning(self, options: PlanningOptions) -> None:
        """Read Google first when its times are to be sent and the saved copy misses some of
        the four weeks; a failed read leaves what was saved, and the preview says which
        days it holds. Quitting stops it. A dialog opened again meanwhile is a new request:
        it gets nothing of this one, whose instruction and parts it no longer shows."""
        request = self._planning_request
        first = self._planning_first()
        if self._planning_google_due(options, first):
            self.planning_dialog.show_reading()
            try:
                await self._sync_calendar(quiet=True)
            except AuthenticationRequiredError:
                if request == self._planning_request:
                    self.planning_dialog.show_problem(_PLAN_SIGN_IN)
                raise  # _run reports it as Gmail's, as for any calendar sync.
        try:
            plan = await self.backend.prepare_planning(options, first, self.zone)
        except ConfigurationError as exc:
            log_failure(exc)
            if request == self._planning_request:
                self.planning_dialog.show_problem(configuration_guidance(exc))
            return
        except Exception as exc:
            log_failure(exc)
            if request == self._planning_request:
                self.planning_dialog.show_problem(_PLAN_FAILED)
            return
        if request != self._planning_request:
            return
        self._planning_plan = plan
        self.planning_dialog.show_preview(plan.preview)

    def _request_planning_ask(self, agreed: bool) -> None:
        if not self.start(lambda: self._ask_planning(agreed), cancellable=False):
            self.planning_dialog.show_problem(_BUSY)

    async def _ask_planning(self, agreed: bool) -> None:
        plan, self._planning_plan = self._planning_plan, None
        if plan is None:
            return
        self.planning_dialog.show_working()
        cancel = asyncio.Event()
        task = asyncio.create_task(
            self.backend.generate_planning(plan, _ApprovedPreview(agreed), cancel)
        )
        self._planning_cancel, self._planning_task = cancel, task
        try:
            outcome = await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise  # This operation itself was cancelled.
            self.planning_dialog.show_problem(_PLAN_CANCELLED)
            return
        except Exception as exc:
            log_failure(exc)
            self.planning_dialog.show_problem(_PLAN_FAILED)
            return
        finally:
            self._planning_cancel = self._planning_task = None
        if outcome.status is PlanningStatus.PROPOSED:
            assert outcome.plan is not None
            prepared = plan

            def overlaps(
                changes: Sequence[EventChange], ticked: Sequence[bool]
            ) -> tuple[tuple[str, ...], ...]:
                return overlaps_for(changes, ticked, prepared)

            self.planning_dialog.show_proposals(
                outcome.plan, self.zone, self._local_today(), overlaps
            )
        elif outcome.status is PlanningStatus.DECLINED:
            self.planning_dialog.show_problem(_PLAN_DECLINED)
        elif outcome.status is PlanningStatus.CANCELLED:
            self.planning_dialog.show_problem(_PLAN_CANCELLED)
        else:
            self.planning_dialog.show_problem(planning_problem_text(outcome.error_code))

    def _cancel_planning(self) -> None:
        if self._planning_cancel is not None:
            self._planning_cancel.set()
        if self._planning_task is not None:
            self._planning_task.cancel()

    def _request_apply_planning(self, changes: object) -> None:
        if isinstance(changes, tuple) and changes:
            kept: tuple[EventChange, ...] = changes
            if not self.start(lambda: self._apply_planning(kept), cancellable=False):
                self.planning_dialog.keep_reviewing(_BUSY)

    async def _apply_planning(self, changes: tuple[EventChange, ...]) -> None:
        try:
            batch = await self.backend.apply_calendar_changes(changes)
        except _STALE as exc:
            log_failure(exc)
            self.planning_dialog.keep_reviewing(_PLAN_STALE)
            await self._refresh_calendar()
            return
        except Exception as exc:
            log_failure(exc)
            self.planning_dialog.keep_reviewing(_PLAN_FAILED)
            return
        self.planning_dialog.accept()
        self.planning_dialog.forget_instruction()

        async def undo() -> None:
            await self.backend.undo_calendar_changes(batch)

        self._offer_undo("Undo AI changes", undo)
        count = len(batch.changes)
        self.status.setText(f"Applied {count} change{'s' if count != 1 else ''} from Groq.")
        await self._refresh_views()

    # Break down with AI (ADR 0033). Preparing and asking open Groq; applying, dismissing and
    # undoing are local. The service enforces every rule; the window only walks the dialog.

    def _request_breakdown(self, action: Action) -> None:
        self._breakdown_plan = self._breakdown_proposal = None
        self._breakdown_request += 1
        self._breakdown_task_id = action.public_id
        self.breakdown_dialog.start_new(action)
        self.dialog_guard.show_dialog(self.breakdown_dialog)

    def _request_breakdown_preview(self, options: object) -> None:
        if isinstance(options, BreakdownOptions):
            chosen = options
            started = self.start(
                lambda: self._prepare_breakdown(chosen), cancelled=_BREAKDOWN_CANCELLED
            )
            if not started:
                self.breakdown_dialog.show_problem(_BUSY)

    async def _prepare_breakdown(self, options: BreakdownOptions) -> None:
        """Build the preview. A dialog opened again meanwhile is a new request: it gets
        nothing of this one. Preparing again replaces the plan; only what the owner ends
        (by asking, or by closing the preview) is recorded."""
        request = self._breakdown_request
        public_id = self._breakdown_task_id
        if public_id is None:
            return
        try:
            plan = await self.backend.prepare_breakdown(public_id, options)
        except ConfigurationError as exc:
            log_failure(exc)
            if request == self._breakdown_request:
                self.breakdown_dialog.show_problem(configuration_guidance(exc))
            return
        except (BreakdownUnavailableError, BreakdownNotFoundError) as exc:
            log_failure(exc)
            if request == self._breakdown_request:
                self.breakdown_dialog.show_problem(str(exc))  # Static; names no task.
            await self._refresh_actions()
            return
        except Exception as exc:
            log_failure(exc)
            if request == self._breakdown_request:
                self.breakdown_dialog.show_problem(_BREAKDOWN_FAILED)
            return
        if request != self._breakdown_request or self.breakdown_dialog.isHidden():
            return
        self._breakdown_plan = plan
        self.breakdown_dialog.show_preview(plan.preview)

    def _request_breakdown_ask(self, agreed: bool) -> None:
        if not self.start(lambda: self._ask_breakdown(agreed), cancellable=False):
            self.breakdown_dialog.show_problem(_BUSY)

    async def _ask_breakdown(self, agreed: bool) -> None:
        plan, self._breakdown_plan = self._breakdown_plan, None
        if plan is None:
            return
        self.breakdown_dialog.show_working()
        cancel = asyncio.Event()
        task = asyncio.create_task(
            self.backend.run_breakdown(plan, _ApprovedPreview(agreed), cancel)
        )
        self._breakdown_cancel, self._breakdown_run = cancel, task
        try:
            outcome = await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise  # This operation itself was cancelled.
            await self._close_breakdown(plan, BreakdownEnding.CANCELLED)
            self.breakdown_dialog.show_problem(_BREAKDOWN_CANCELLED)
            return
        except Exception as exc:
            log_failure(exc)
            # The owner approved this generation, so the history says how it ended.
            await self._close_breakdown(plan, BreakdownEnding.FAILED, _BREAKDOWN_UNEXPECTED)
            self.breakdown_dialog.show_problem(_BREAKDOWN_FAILED)
            return
        finally:
            self._breakdown_cancel = self._breakdown_run = None
        if plan.preview.first_use and outcome.status is not BreakdownStatus.DECLINED:
            await self._refresh_owner_consents()  # A first use recorded its consent.
        if outcome.status is BreakdownStatus.PROPOSED:
            assert outcome.proposal is not None
            if self.breakdown_dialog.isHidden():  # Closed as the answer arrived.
                await self._dismiss_breakdown(outcome.proposal.generation_id)
                return
            self._breakdown_proposal = outcome.proposal
            self.breakdown_dialog.show_proposal(outcome.proposal)
        elif outcome.status is BreakdownStatus.NO_STEPS:
            self.breakdown_dialog.show_problem(_BREAKDOWN_NO_STEPS)
        elif outcome.status is BreakdownStatus.DECLINED:
            self.breakdown_dialog.show_problem(_BREAKDOWN_DECLINED)
        elif outcome.status is BreakdownStatus.CANCELLED:
            self.breakdown_dialog.show_problem(_BREAKDOWN_CANCELLED)
        else:
            self.breakdown_dialog.show_problem(breakdown_problem_text(outcome.error_code))

    def _cancel_breakdown(self) -> None:
        if self._breakdown_cancel is not None:
            self._breakdown_cancel.set()
        if self._breakdown_run is not None:
            self._breakdown_run.cancel()

    async def _close_breakdown(
        self, plan: BreakdownPlan, ending: BreakdownEnding, error_code: str | None = None
    ) -> None:
        """Record a generation that ended outside a run's own result; a failure to record
        changes nothing else."""
        try:
            await self.backend.close_breakdown(plan, ending, error_code)
        except Exception as exc:
            log_failure(exc)

    async def _dismiss_breakdown(self, generation_id: str) -> None:
        try:
            await self.backend.dismiss_breakdown(generation_id)
        except Exception as exc:
            log_failure(exc)

    def _breakdown_finished(self, _result: int) -> None:
        """The dialog closed: a preview nobody asked is declined, and a proposal nobody
        applied is dismissed. Neither changes the task."""
        self._breakdown_request += 1  # A prepare still running shows nothing.
        if not self._closing:  # Quitting records them itself, before its tasks are stopped.
            self._review_task(self._settle_breakdown())

    async def _settle_breakdown(self) -> None:
        """Record what a closed dialog left: a previewed generation as declined, a proposal
        as dismissed."""
        plan, self._breakdown_plan = self._breakdown_plan, None
        proposal, self._breakdown_proposal = self._breakdown_proposal, None
        if plan is not None:
            await self._close_breakdown(plan, BreakdownEnding.DECLINED)
        if proposal is not None:
            await self._dismiss_breakdown(proposal.generation_id)

    def _request_apply_breakdown(self, kept: object) -> None:
        if isinstance(kept, tuple) and kept:
            chosen: tuple[KeptStep, ...] = kept
            if not self.start(lambda: self._apply_breakdown(chosen), cancellable=False):
                self.breakdown_dialog.keep_reviewing(_BUSY)

    async def _apply_breakdown(self, kept: tuple[KeptStep, ...]) -> None:
        proposal = self._breakdown_proposal
        if proposal is None:
            self.breakdown_dialog.keep_reviewing(_BREAKDOWN_FAILED)
            return
        try:
            applied = await self.backend.apply_breakdown(proposal, kept)
        except (BreakdownConflictError, BreakdownNotFoundError) as exc:
            log_failure(exc)
            self.breakdown_dialog.keep_reviewing(str(exc))  # Static; names no task.
            await self._refresh_actions()
            return
        except Exception as exc:
            log_failure(exc)
            self.breakdown_dialog.keep_reviewing(_BREAKDOWN_FAILED)
            return
        self._breakdown_proposal = None  # Applied: closing has nothing to dismiss.
        self.breakdown_dialog.finish_applied()
        generation_id, revision = applied.generation_id, applied.action.revision

        async def undo() -> None:
            await self.backend.undo_breakdown(generation_id, revision)

        self._offer_undo("Undo breakdown", undo)
        count = applied.added
        self.status.setText(f"Added {count} step{'s' if count != 1 else ''} from Groq.")
        await self._refresh_plan()

    def _set_breakdown_access(self) -> None:
        """Whether Break down with AI can be offered: a Groq key and model, and email
        analysis that isn't on this computer for tasks made from mail."""
        self.actions_panel.set_breakdown_access(
            ai_ready=self._ai_ready,
            local_mail=self._email_analysis_mode is AnalysisMode.LOCAL,
        )

    def _open_calendar_link(self, event: GoogleEvent) -> None:
        link = None if event.web_link is None else str(event.web_link)
        if link is not None and is_calendar_link(link):
            QDesktopServices.openUrl(QUrl(link))

    # Drafts. Creating, opening and deleting use start(); the open draft's writes go
    # through draft_writes, so typing never makes the window busy.

    def _request_reply(self, account_email: str, message_id: str) -> None:
        self._start_from_link(
            lambda: self._open_new_draft(
                lambda: self.backend.create_reply_draft(account_email, message_id)
            )
        )

    def _request_action_draft(self, kind: DraftKind, action: Action) -> None:
        public_id = action.public_id
        self.start(
            lambda: self._open_new_draft(
                lambda: self.backend.create_draft_for_action(public_id, kind)
            ),
            cancellable=False,
        )

    def _open_task_notes(self, value: object) -> None:
        if not isinstance(value, Action):
            return

        async def open_notes() -> None:
            await self.draft_writes.drain()
            if not await self._save_inline_draft():
                return
            self._show_page("notes")
            self.drafts_panel.set_task_context(value.public_id)
            await self._refresh_drafts()

        self._start_or_busy(open_notes)

    def _request_draft(self, kind: str, value: object) -> None:
        if kind == NEW_DRAFT and isinstance(value, DraftKind):
            new_kind = value
            project = (
                self.drafts_panel.project_for_new_note()
                if new_kind is DraftKind.NOTE
                and self.workspace.current_page() in ("drafts", "notes")
                and self.drafts_panel.view() is WritingView.NOTES
                else None
            )

            def create() -> Awaitable[Draft]:
                if project is None:
                    return self.backend.create_draft(new_kind)
                return self.backend.create_draft(new_kind, project)

            self.start(lambda: self._open_new_draft(create), cancellable=False)
        elif isinstance(value, DraftSummary):
            summary = value
            if kind == OPEN_DRAFT:
                self.start(lambda: self._open_draft(summary), cancellable=False)
            elif kind == DELETE_DRAFT:
                self.start(lambda: self._delete_draft(summary), cancellable=False)

    def _request_draft_preview(self, value: object) -> None:
        if (
            self._closing
            or self.workspace.current_page() not in ("drafts", "notes")
            or (self.draft_editor.isVisible() and not self.draft_editor.embedded)
            or not isinstance(value, DraftSummary)
        ):
            return

        async def read() -> None:
            selected = self.drafts_panel.selected()
            if selected is None or selected.public_id != value.public_id or self._closing:
                return
            editor = self.draft_editor
            if editor.embedded and editor.draft is not None:
                if (
                    editor.draft.public_id == value.public_id
                    and editor.parentWidget() is self.drafts_panel.editor_host
                ):
                    self.drafts_panel.editor_host.setCurrentWidget(editor)
                    return  # A refresh must never replace the owner's unsaved typing.
                editor.set_switching(True)
                if not await self._save_inline_draft():
                    editor.set_switching(False)
                    self._restore_draft_selection()
                    return
            try:
                draft = await self.backend.get_draft(value.public_id)
            except Exception as exc:
                editor.set_switching(False)
                log_failure(exc)
                return
            selected = self.drafts_panel.selected()
            if (
                not self._closing
                and self.workspace.current_page() in ("drafts", "notes")
                and selected is not None
                and selected.public_id == draft.public_id
            ):
                self.drafts_panel.show_preview(draft)
                self._edit_draft(draft)
            editor.set_switching(False)

        self.draft_writes.run(read)
        task = asyncio.get_running_loop().create_task(self.draft_writes.drain())
        self._draft_reads.add(task)
        task.add_done_callback(self._draft_reads.discard)

    async def _open_new_draft(self, create: Callable[[], Awaitable[Draft]]) -> None:
        await self.draft_writes.drain()
        editor = self.draft_editor
        editor.set_switching(True)
        try:
            if not await self._save_inline_draft():
                return
            try:
                draft = await create()
            except SourceNotFoundError as exc:
                log_failure(exc)
                self.status.setText(_NO_SOURCE)
                return
            except _STALE as exc:
                await self._stale(exc)
                return
            self._edit_draft(draft)
        finally:
            editor.set_switching(False)
        self.status.setText(f"{KIND_NAMES[draft.kind]} draft started. It saves as you type.")
        await self._refresh_drafts()
        if self.draft_editor.embedded:
            self.drafts_panel.select_draft(draft.public_id)

    async def _open_draft(self, summary: DraftSummary) -> None:
        await self._open_draft_by_id(summary.public_id)

    def _edit_draft(self, draft: Draft) -> None:
        inline = self.workspace.current_page() in ("drafts", "notes")
        reply = self.workspace.current_page() == "mail_current" and draft.kind is DraftKind.REPLY
        if not inline:
            self.drafts_panel.restore_list_controls()
        self.draft_editor.set_embedded(
            self.drafts_panel.editor_host
            if inline
            else self.workspace.detail.reply_host
            if reply
            else None,
            window=self,
        )
        if inline:
            # A draft shows in its own view: a note in Notes, any other kind in Drafts.
            view = WritingView.of(draft.kind)
            if self.drafts_panel.view() is not view:
                self._show_page(view.value)
            self.drafts_panel.keep_shown(draft)
        self.draft_editor.load(draft, self.zone)
        if inline:
            self.drafts_panel.open_button.hide()
            self.drafts_panel.delete_button.setProperty("variant", "ghost")
            take_widget(self.drafts_panel.delete_button)
            self.draft_editor._buttons.addWidget(
                self.drafts_panel.delete_button, 0, 0, Qt.AlignmentFlag.AlignLeft
            )
            self.drafts_panel.editor_host.addWidget(self.draft_editor)
            self.drafts_panel.editor_host.setCurrentWidget(self.draft_editor)
            self.draft_editor.show()
            self.drafts_panel.select_draft(draft.public_id)
        elif reply:
            self.workspace.detail.show_reply_editor(self.draft_editor)
        else:
            self.dialog_guard.show_dialog(self.draft_editor)

    async def _save_inline_draft(self) -> bool:
        editor = self.draft_editor
        draft = editor.draft
        if not editor.embedded or draft is None:
            return True
        if editor.in_conflict or editor.current_edit() is None or editor.ai_active():
            editor.set_status("Finish editing this draft before switching drafts.")
            return False
        if (edit := editor.final_edit()) is not None:
            return await self._autosave_draft(draft.public_id, edit)
        return draft.public_id not in self._unsaved_drafts

    def _restore_draft_selection(self) -> None:
        draft = self.draft_editor.draft
        if draft is not None:
            self.drafts_panel.select_draft(draft.public_id)

    # Writing with AI. Every step runs in draft_writes after pending autosaves; the
    # generation itself is a task of its own, so Cancel and quitting can stop it.

    async def _offer_drafting(self) -> None:
        editor = self.draft_editor
        draft = editor.draft
        if draft is None:
            return
        try:
            parts = await self.backend.available_drafting_parts(draft.public_id)
        except ConfigurationError as exc:
            log_failure(exc)
            editor.ai_failed(configuration_guidance(exc))
            return
        except Exception as exc:
            log_failure(exc)
            editor.ai_failed(_AI_FAILED)
            return
        if editor.reply_mode:
            # The compact reply card cannot fit the context form or consent preview.
            # Move the same editor, preserving unsaved text and its autosave queue.
            take_widget(editor)
            editor.set_embedded(None, window=self)
            editor.resize(720, 640)
            self.workspace.detail.reply_host.hide()
            self.workspace.detail.reply_key = None
            self.dialog_guard.show_dialog(editor)
        editor.offer_ai(parts)

    async def _prepare_drafting(self, options: DraftingOptions) -> None:
        editor = self.draft_editor
        draft = editor.draft
        if draft is None or not editor.ai_active():
            return
        try:
            plan = await self.backend.prepare_drafting(draft.public_id, options)
        except DraftingContextError as exc:
            log_failure(exc)
            editor.ai_failed(str(exc))  # Static messages that name no mail content.
            return
        except _DRAFT_STALE as exc:
            log_failure(exc)
            editor.show_conflict()
            editor.ai_failed("")
            return
        except AuthenticationRequiredError as exc:
            log_failure(exc)
            editor.ai_failed("Connect Gmail to download the email, then try again.")
            return
        except ConfigurationError as exc:
            log_failure(exc)
            editor.ai_failed(configuration_guidance(exc))
            return
        except ProviderError as exc:
            log_failure(exc)
            editor.ai_failed("Gmail is offline or unavailable, so the email couldn't be read.")
            return
        except Exception as exc:
            log_failure(exc)
            editor.ai_failed(_AI_FAILED)
            return
        if not editor.ai_active():
            return  # Cancelled while preparing.
        self._drafting_plan = plan
        editor.show_ai_preview(plan.preview, drafting_disclosure_lines(plan.preview))

    async def _generate_draft(self, agreed: bool) -> None:
        editor = self.draft_editor
        plan, self._drafting_plan = self._drafting_plan, None
        if plan is None or not editor.ai_active():
            return
        cancel = asyncio.Event()
        task = asyncio.create_task(self.backend.generate_draft(plan, _ApprovedGate(agreed), cancel))
        self._drafting_cancel, self._drafting_task = cancel, task
        try:
            outcome = await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise  # This queue task itself was cancelled.
            await self._after_cancelled_generation(plan)
            return
        except Exception as exc:
            log_failure(exc)
            editor.ai_failed(_AI_FAILED)
            return
        finally:
            self._drafting_cancel = self._drafting_task = None
        if outcome.status is DraftingStatus.GENERATED:
            assert outcome.draft is not None and outcome.version_number is not None
            editor.ai_generated(
                outcome.draft,
                outcome.version_number,
                outcome.previous_version,
                outcome.missing_context,
            )
            await self._refresh_drafts()
        elif outcome.status is DraftingStatus.DECLINED:
            editor.ai_failed(_AI_DECLINED)
        elif outcome.status is DraftingStatus.CANCELLED:
            editor.ai_failed(_AI_CANCELLED)
        else:
            editor.ai_failed(error_guidance(outcome.error_code or "AI_PROVIDER_ERROR"))

    async def _after_cancelled_generation(self, plan: DraftingPlan) -> None:
        """Cancel can arrive just as Groq's text is saved; show whatever was stored."""
        editor = self.draft_editor
        try:
            stored = await self.backend.get_draft(plan.public_id)
        except Exception as exc:
            log_failure(exc)
            return
        current = editor.draft
        if (
            current is not None
            and current.public_id == stored.public_id
            and stored.revision != current.revision
            and not self._closing
        ):
            editor.restored(stored, 0)
            editor.set_status(
                "Groq finished before Cancel took effect; Versions has your earlier text."
            )

    def _cancel_drafting(self) -> None:
        """Drop a previewed plan and stop a generation; nothing is written after this."""
        self._drafting_plan = None
        if self._drafting_cancel is not None:
            self._drafting_cancel.set()
        if self._drafting_task is not None and not self._drafting_task.done():
            self._drafting_task.cancel()

    async def _delete_draft(self, summary: DraftSummary) -> None:
        await self.draft_writes.drain()
        if not await self._save_inline_draft():
            return
        editor = self.draft_editor
        if (
            editor.embedded
            and editor.draft is not None
            and editor.draft.public_id == summary.public_id
        ):
            summary = summary.model_copy(update={"revision": editor.draft.revision})
        if (
            await self._unless_stale(self.backend.delete_draft(summary.public_id, summary.revision))
            is _GONE
        ):
            return
        if (
            editor.embedded
            and editor.draft is not None
            and editor.draft.public_id == summary.public_id
        ):
            editor.force_close()
            editor.draft = None
            self.drafts_panel.editor_host.setCurrentIndex(0)
        public_id = summary.public_id

        async def undo() -> None:
            await self.backend.restore_draft(public_id)

        self._offer_undo("Undo delete", undo)
        self.status.setText(f"Deleted: {summary.display_title}.")
        await self._refresh_views()

    def _connect_draft_editor(self, editor: DraftEditor) -> None:
        writes = self.draft_writes
        editor.autosave_requested.connect(self._queue_autosave)
        editor.checkpoint_requested.connect(lambda: writes.run(self._checkpoint_draft))
        editor.versions_requested.connect(lambda: writes.run(self._list_draft_versions))
        editor.version_requested.connect(
            lambda number: writes.run(lambda: self._show_draft_version(number))
        )
        editor.restore_requested.connect(
            lambda number: writes.run(lambda: self._restore_draft_version(number))
        )
        editor.save_as_new_requested.connect(
            lambda edit: writes.run(lambda: self._save_draft_as_new(edit))
        )
        editor.export_requested.connect(
            lambda path, text: writes.run(lambda: self._export_draft(Path(path), text))
        )
        editor.close_requested.connect(lambda edit: writes.run(lambda: self._close_draft(edit)))
        editor.ai_parts_requested.connect(lambda: writes.run(self._offer_drafting))
        editor.ai_prepare_requested.connect(
            lambda options: writes.run(lambda: self._prepare_drafting(options))
        )
        editor.ai_generate_requested.connect(
            lambda agreed: writes.run(lambda: self._generate_draft(agreed))
        )
        editor.ai_cancel_requested.connect(self._cancel_drafting)
        editor.project_requested.connect(self._queue_note_project)
        editor.task_requested.connect(self._queue_note_task)
        editor.task_search_requested.connect(self._search_note_tasks)

    # A note's links (ADR 0027). Each change names its note when the owner makes it, as an
    # autosave does: a draft switch queued ahead of it must not send it to another note.

    def _queue_note_project(self, project: object) -> None:
        draft = self.draft_editor.draft
        if draft is None:
            return
        public_id, chosen = draft.public_id, project if isinstance(project, str) else None

        def change(revision: int) -> Awaitable[Draft]:
            return self.backend.set_note_project(public_id, revision, chosen)

        self.draft_writes.run(lambda: self._save_note_link(public_id, change))

    def _queue_note_task(self, task: object) -> None:
        draft = self.draft_editor.draft
        if draft is None:
            return
        public_id, chosen = draft.public_id, task if isinstance(task, str) else None

        def change(revision: int) -> Awaitable[Draft]:
            return self.backend.set_note_task(public_id, revision, chosen)

        self.draft_writes.run(lambda: self._save_note_link(public_id, change))

    def _holds(self, public_id: str) -> bool:
        draft = self.draft_editor.draft
        return draft is not None and draft.public_id == public_id

    async def _save_note_link(
        self, public_id: str, change: Callable[[int], Awaitable[Draft]]
    ) -> None:
        """Save one change to note ``public_id``'s links at its latest revision; typing
        waiting to be saved goes first (DraftWrites). When the editor has since moved to
        another draft, the change still goes to the note it was made for, at that note's
        current revision, and the editor's draft is left alone."""
        editor = self.draft_editor
        current = editor.draft
        held = current is not None and current.public_id == public_id
        if held and editor.in_conflict:
            editor.links_failed("Finish editing this note before changing its links.")
            return
        try:
            if current is not None and held:
                revision = current.revision
            else:
                revision = (await self.backend.get_draft(public_id)).revision
            saved = await change(revision)
        except _DRAFT_STALE as exc:
            log_failure(exc)
            if self._holds(public_id):
                editor.show_conflict()
            return
        except NoteLinkError as exc:
            log_failure(exc)
            if self._holds(public_id):
                editor.links_failed(str(exc))  # Fixed messages, never owner text.
            # Archived or deleted elsewhere: reload the projects, so it isn't offered again.
            await self._refresh_actions()
            await self._refresh_drafts()
            return
        except Exception as exc:
            log_failure(exc)
            if self._holds(public_id):
                editor.links_failed("The note's links weren't saved. Try again.")
            return
        if self._holds(public_id):
            editor.links_saved(saved)
            self.drafts_panel.keep_shown(saved)
        await self._refresh_drafts()

    def _search_note_tasks(self, text: str) -> None:
        self._read_task_choices(text, self.draft_editor.task_picker, self.backend.task_choices)

    def _read_task_choices(
        self,
        text: str,
        picker: TaskPickerDialog,
        choices: Callable[[str], Awaitable[tuple[TaskChoice, ...]]],
    ) -> None:
        """Ask ``choices`` for the tasks matching ``text`` beside any running operation, and
        show them in ``picker`` while it is open and still shows that text. Only the newest
        search answers; a note's Link to task and Schedule task share the count, since one
        picker is open at a time."""
        if self._closing:
            return
        self._task_choice_read += 1
        read_id = self._task_choice_read

        async def read() -> None:
            try:
                tasks = await choices(text)
            except Exception as exc:
                log_failure(exc)
                if read_id == self._task_choice_read and not self._closing:
                    picker.show_failed()
                return
            current = read_id == self._task_choice_read and text == picker.query.text()
            if not self._closing and current and picker.isVisible():
                picker.show_choices(tasks)

        task = asyncio.get_running_loop().create_task(read())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    def _queue_autosave(self, edit: DraftEdit) -> None:
        draft = self.draft_editor.draft
        if draft is not None:
            public_id = draft.public_id
            self.draft_writes.autosave(lambda: self._autosave_draft(public_id, edit))

    async def _autosave_draft(self, public_id: str, edit: DraftEdit) -> bool:
        """Save ``edit`` at the editor's latest revision; False when it was not saved."""
        editor = self.draft_editor
        draft = editor.draft
        if draft is None or draft.public_id != public_id or editor.in_conflict:
            return False
        try:
            saved = await self.backend.autosave_draft(public_id, draft.revision, edit)
        except _DRAFT_STALE as exc:
            self._unsaved_drafts.add(public_id)
            log_failure(exc)
            editor.show_conflict()
            return False
        except Exception as exc:
            self._unsaved_drafts.add(public_id)
            log_failure(exc)
            editor.save_failed()
            return False
        editor.saved(saved, edit)
        self._unsaved_drafts.discard(public_id)
        await self._refresh_drafts()
        return True

    def _writable_draft(self) -> Draft | None:
        editor = self.draft_editor
        return None if editor.in_conflict else editor.draft

    async def _checkpoint_draft(self) -> None:
        editor = self.draft_editor
        draft = self._writable_draft()
        if draft is None:
            return
        try:
            info = await self.backend.checkpoint_draft(draft.public_id, draft.revision)
        except _DRAFT_STALE as exc:
            log_failure(exc)
            editor.show_conflict()
            return
        except Exception as exc:
            log_failure(exc)
            editor.set_status("Couldn't save a version; try again.")
            return
        editor.checkpointed(info)

    async def _list_draft_versions(self) -> None:
        editor = self.draft_editor
        draft = editor.draft
        if draft is None:
            return
        try:
            versions = await self.backend.draft_versions(draft.public_id)
        except Exception as exc:
            log_failure(exc)
            editor.set_status("Couldn't load the saved versions; try again.")
            return
        editor.show_versions(versions, self._local_today())

    async def _show_draft_version(self, number: int) -> None:
        editor = self.draft_editor
        draft = editor.draft
        if draft is None:
            return
        try:
            version = await self.backend.draft_version(draft.public_id, number)
        except Exception as exc:
            log_failure(exc)
            editor.set_status("Couldn't load that version; try again.")
            return
        editor.show_version(version)

    async def _restore_draft_version(self, number: int) -> None:
        editor = self.draft_editor
        draft = self._writable_draft()
        if draft is None:
            editor.restore_failed("Save your text as a new draft first.")
            return
        try:
            restored = await self.backend.restore_draft_version(
                draft.public_id, draft.revision, number
            )
        except _DRAFT_STALE as exc:
            log_failure(exc)
            editor.show_conflict()
            editor.restore_failed("")
            return
        except Exception as exc:
            log_failure(exc)
            editor.restore_failed("Couldn't restore that version; try again.")
            return
        editor.restored(restored, number)

    async def _save_draft_as_new(self, edit: DraftEdit) -> None:
        editor = self.draft_editor
        draft = editor.draft
        if draft is None:
            return
        try:
            copy = await self.backend.save_draft_as_new(draft.public_id, edit)
            self._unsaved_drafts.discard(draft.public_id)
        except Exception as exc:
            log_failure(exc)
            editor.set_status("Couldn't save a new draft; try again.")
            return
        editor.continue_as(copy)
        await self._refresh_drafts()

    async def _export_draft(self, path: Path, text: str) -> None:
        """Write the owner's chosen file in a worker thread, replacing it atomically."""
        editor = self.draft_editor
        try:
            await asyncio.to_thread(write_text_atomically, path, text, overwrite=True)
        except Exception as exc:
            log_failure(exc)
            editor.set_status(_DRAFT_EXPORT_FAILED)
            return
        count = len(placeholders(text))
        editor.set_status(f"Exported {path.name}." + (f" {still_to_fill(count)}" if count else ""))

    async def _close_draft(self, edit: DraftEdit | None) -> None:
        """Save any unsaved text and a version, then let the editor close."""
        editor = self.draft_editor
        draft = editor.draft
        if draft is None:
            editor.finish_closed()
            return
        if edit is not None and not await self._autosave_draft(draft.public_id, edit):
            editor.cancel_close(None if editor.in_conflict else _DRAFT_CLOSE_FAILED)
            return
        draft = editor.draft
        assert draft is not None
        try:
            await self.backend.checkpoint_draft(draft.public_id, draft.revision)
        except _DRAFT_STALE as exc:
            log_failure(exc)
            editor.show_conflict()
            editor.cancel_close()
            return
        except Exception as exc:
            log_failure(exc)
            editor.cancel_close(_DRAFT_CLOSE_FAILED)
            return
        editor.finish_closed()
        if not self._closing:
            self.status.setText(f"Saved: {draft.display_title}.")
            await self._refresh_drafts()
            await self._apply_pending_brief()

    def _local_running(self) -> bool:
        return self._local_run is not None and not self._local_run.done()

    def _start_local_run(self, operation: Callable[[asyncio.Event], Awaitable[None]]) -> bool:
        if (
            self._closing
            or self._local_running()
            or (self.task is not None and not self.task.done())
        ):
            return False
        self._local_cancel = asyncio.Event()
        self._local_run = asyncio.create_task(
            self._run(
                lambda: operation(self._local_cancel),
                "Local analysis stopped. Completed summaries remain cached; "
                "Sync resumes from the cache.",
                background=True,
            )
        )
        self._set_busy(False)
        return True

    def start(
        self,
        operation: Callable[[], Awaitable[None]],
        *,
        cancellable: bool = True,
        cancelled: str = _CANCELLED,
    ) -> bool:
        """Serialize foreground work while an independent local analysis may continue.

        Returns whether this operation started; it does not while closing or busy.
        ``cancelled`` is what the status line says when Cancel or quitting stops it.
        """
        if self._closing or (self.task is not None and not self.task.done()):
            return False
        self._cancel = asyncio.Event()
        self._cancellable = cancellable
        self._set_busy(True)
        self.task = asyncio.create_task(self._run(operation, cancelled))
        return True

    async def _run(
        self, operation: Callable[[], Awaitable[None]], cancelled: str, *, background: bool = False
    ) -> None:
        failed = True
        try:
            await operation()
            failed = False
        except asyncio.CancelledError:
            failed = False
            self.status.setText(cancelled)
        except AuthenticationRequiredError as exc:
            log_failure(exc)
            self._set_account(None)
            # The one Google sign-in went with it: no Google times for Plan with AI, and the
            # page reads again without the saved Google events the backend forgot.
            self._calendar_allowed = None
            self._read_calendar()
            self.connection.setText("Gmail: session expired or missing. Connect Gmail to continue.")
            self.status.setText("Sign in to Gmail, then retry. The saved brief is still available.")
        except ConfigurationError as exc:
            log_failure(exc)
            self.status.setText(configuration_guidance(exc))
        except BriefDateError as exc:
            log_failure(exc)
            self.status.setText(str(exc))  # Static: the dates that can be briefed.
        except ProviderError as exc:
            log_failure(exc)
            self.status.setText("Provider unavailable. Check your connection and retry.")
        except Exception as exc:
            log_failure(exc)
            # Validation and HTTP exceptions can contain secret or mail-derived values.
            self.status.setText("Operation failed. The displayed saved brief is unchanged.")
        finally:
            if self._automatic_active and (background or not self._local_running()):
                self._automatic_active = False
                if failed:
                    self.status.setText(_AUTOMATIC + self.status.text())
            if self.cached_dialog.isVisible() and not self.cached_dialog.has_page:
                self.cached_dialog.set_status(self.status.text())
            if self.settings_dialog.isVisible():
                self.settings_dialog.status.setText(self.status.text())
            if background or not self._local_running():
                self.review_panel.hide()
                self.consent_panel.hide()
                clear_list(self.shortlist)
                self.disclosure.setText("")
                self._review = None
                self._consent = None
                self._leave_run_page()
                if self._pending_brief is not None:
                    self.workspace.defer_brief_update()
                else:
                    self.workspace.finish_progressive()
            if background:
                self._local_run = None
                self._set_busy(self.task is not None and not self.task.done())
            else:
                self._set_busy(False)

    async def _open_cached(self) -> None:
        self.cached_dialog.show_today()  # Today in the owner's zone, each time it opens.
        self.cached_dialog.configure(await self.backend.cached_accounts())
        self.dialog_guard.show_dialog(self.cached_dialog)
        selected = self.cached_dialog.selection()
        if selected is not None:
            await self._load_cached_page(*selected, 0)
        else:
            self.status.setText("No cached Gmail accounts. Connect and sync to save metadata.")

    def _request_cached_page(self, account_id: int, day: date, offset: int) -> None:
        self.start(lambda: self._load_cached_page(account_id, day, offset))

    async def _load_cached_page(self, account_id: int, day: date, offset: int) -> None:
        self.cached_dialog.begin_load()
        self.cached_dialog.show_page(await self.backend.cached_messages(account_id, day, offset))
        self.status.setText("Showing saved metadata. No mailbox connection or body retrieval used.")

    def _request_settings(self) -> None:
        """Settings opens at once, even while an operation (a sync, say) runs: opening only
        reads, and what changes settings waits in the dialog until the operation ends. A
        second request while it is still opening (a double-click) does nothing."""
        opening = self._settings_opening
        if (
            self._closing
            or self.settings_dialog.isVisible()
            or (opening is not None and not opening.done())
        ):
            return
        if self.start(self._open_settings):
            self._settings_opening = self.task
            return

        async def beside() -> None:
            try:
                await self._open_settings(beside=True)
            except Exception as exc:  # Nothing else reports a read beside an operation.
                log_failure(exc)
                self.status.setText("Settings couldn't be opened just now. Try again.")

        task = asyncio.get_running_loop().create_task(beside())
        self._settings_opening = task
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    async def _open_settings(self, *, beside: bool = False) -> None:
        """Read what Settings shows, then show it. ``beside`` another operation, the status
        line keeps that operation's words, and the dialog waits for it to finish."""
        try:
            preferences = await self.backend.get_preferences()
        except ConfigurationError as exc:
            log_failure(exc)
            # A corrupt settings file must remain repairable from the editor.
            preferences = DesktopPreferences()
        self.settings_dialog.set_preferences(preferences)
        appearance_panel = self.settings_dialog.appearance_panel
        appearance_panel.set_scheme(current_scheme())
        appearance_panel.set_mode(self.appearance.mode)
        appearance_panel.set_choices(self.appearance.transparency, self.appearance.motion)
        panel = self.settings_dialog.preferences_panel
        self._show_local_status(await self.backend.local_ai_status())
        panel.set_zones(str(resolve_timezone(None)), await asyncio.to_thread(region_zones))
        await self._show_auto_send()
        if not beside:
            self.status.setText("Edit connection and AI settings, and your preferences.")
        unavailable: str | None = None
        try:
            panel.set_preferences(await self.backend.get_owner_preferences())
        except PreferencesUnavailableError as exc:
            # Unreadable preferences stay repairable: the panel offers a reset.
            log_failure(exc)
            panel.set_unavailable()
            unavailable = str(exc)
            if not beside:
                self.status.setText(unavailable)
        if beside:  # Loading cleared its status line; the operation may still be running.
            self.settings_dialog.set_busy(self.task is not None and not self.task.done())
            if unavailable is not None:  # In the dialog: the status line is the operation's.
                self.settings_dialog.status.setText(unavailable)
        if self._closing:
            return  # Quitting while it read: there is nothing left to show it over.
        self.dialog_guard.show_dialog(self.settings_dialog)

    def _set_dialog_zones(self) -> None:
        self.cached_dialog.zone = self.zone
        if self.data_dialog is not None:
            self.data_dialog.zone = self.zone

    def _apply_owner_preferences(self, preferences: OwnerPreferences) -> None:
        """The owner's zone for every local day and time shown, and the drafting defaults."""
        self.zone = owner_zone(preferences)
        set_owner_zone(self.zone)
        self.insights_page.follow_day(self._local_today(), self.zone.key)
        self._email_analysis_mode = preferences.analysis_mode
        self._set_breakdown_access()
        self.generate_button.setText(
            "&Sync and summarize"
            if preferences.analysis_mode is AnalysisMode.LOCAL
            else "&Sync and review"
        )
        self._system_zone = not (preferences.time_zone or "").strip()
        self.inbox_panel.set_zone(self.zone)
        self._set_dialog_zones()
        self._render_checked()  # In the new zone.
        self.draft_editor.ai_panel.set_defaults(preferences.draft_tone, preferences.draft_length)
        self.scheduler.configure(
            preferences.refresh_on_launch, preferences.refresh_interval_minutes
        )

    async def _load_owner_preferences(self) -> None:
        """Views only display local data, so unreadable preferences fall back to the system
        zone here; a brief or AI drafting still refuses to run until they are reset."""
        try:
            preferences = await self.backend.get_owner_preferences()
        except Exception as exc:
            log_failure(exc)
            self._apply_owner_preferences(OwnerPreferences.defaults())
            if isinstance(exc, PreferencesUnavailableError):
                self.status.setText(str(exc))
            return
        self._apply_owner_preferences(preferences)

    def _request_save_owner_preferences(self, edit: PreferencesEdit, revision: int) -> None:
        self.start(lambda: self._save_owner_preferences(edit, revision), cancellable=False)

    async def _save_owner_preferences(self, edit: PreferencesEdit, revision: int) -> None:
        try:
            saved = await self.backend.save_owner_preferences(edit, revision)
        except PreferencesConflictError as exc:
            log_failure(exc)
            self.status.setText(str(exc))  # Static; _run shows it in the dialog too.
            return
        await self._owner_preferences_changed(saved, "Preferences saved.")

    async def _reset_owner_preferences(self) -> None:
        saved = await self.backend.reset_owner_preferences()
        await self._owner_preferences_changed(saved, "Preferences reset to the defaults.")

    async def _owner_preferences_changed(self, saved: OwnerPreferences, message: str) -> None:
        self._apply_owner_preferences(saved)
        self.settings_dialog.preferences_panel.set_preferences(saved)
        await self._show_auto_send()
        await self._refresh_ai_status()
        self.status.setText(message)
        await self._refresh_views()

    def _change_scheme(self, scheme: ColorScheme) -> None:
        """Apply the owner's colours at once, whatever else is running, in the mode in
        effect, then save them."""
        if self._retheme(scheme, current_mode()):
            self._save_appearance(self.appearance.model_copy(update={"color_scheme": scheme}))

    def _change_mode(self, choice: ModeChoice) -> None:
        """Apply light, dark or the system's mode at once, then save the choice."""
        if self._retheme(current_scheme(), self._theme_mode(choice)):
            self._save_appearance(self.appearance.model_copy(update={"mode": choice}))

    def _system_mode_changed(self, scheme: Qt.ColorScheme) -> None:
        """The system went light or dark: follow it, unless the owner keeps one mode."""
        if self.appearance.mode is ModeChoice.SYSTEM:
            self._retheme(current_scheme(), self._theme_mode(ModeChoice.SYSTEM))

    def _theme_mode(self, choice: ModeChoice) -> ThemeMode:
        application = QApplication.instance()
        system = (
            system_mode(application) if isinstance(application, QApplication) else current_mode()
        )
        return theme_mode(choice, system)

    def _retheme(self, scheme: ColorScheme, mode: ThemeMode) -> bool:
        """Apply ``scheme`` in ``mode``; False, with the panel showing what is in effect,
        when it fails (apply_theme has put back what was there)."""
        application = QApplication.instance()
        if not isinstance(application, QApplication):
            return False
        if scheme is current_scheme() and mode is current_mode():
            return True
        try:
            apply_theme(application, mode, scheme)
        except Exception as exc:
            log_failure(exc)
            panel = self.settings_dialog.appearance_panel
            panel.set_scheme(current_scheme())
            panel.set_mode(self.appearance.mode)
            self.settings_dialog.status.setText("The colours couldn't be changed.")
            return False
        return True

    def _change_transparency(self, transparency: Transparency) -> None:
        self.glass_accessibility.set_choices(transparency, self.appearance.motion)
        self._save_appearance(self.appearance.model_copy(update={"transparency": transparency}))

    def _change_motion(self, motion: Motion) -> None:
        self.glass_accessibility.set_choices(self.appearance.transparency, motion)
        self._save_appearance(self.appearance.model_copy(update={"motion": motion}))

    def _save_appearance(self, appearance: Appearance) -> None:
        self.appearance = appearance
        if self.appearance_writes is not None:
            self.appearance_writes.save(appearance)

    def _appearance_not_saved(self) -> None:
        """Said in Settings (opening it clears its line), and on the status line when
        Settings is closed: a switch of the Calendar's view saves too."""
        self.settings_dialog.status.setText(
            "The appearance couldn't be saved. It stays until Forewit closes."
        )
        if not self.settings_dialog.isVisible():
            self.status.setText(
                "Your appearance and Calendar view couldn't be saved on this computer. They "
                "stay until Forewit closes."
            )

    def _request_save_preferences(self, preferences: DesktopPreferences) -> None:
        self.start(lambda: self._save_preferences(preferences), cancellable=False)

    async def _save_preferences(self, preferences: DesktopPreferences) -> None:
        await self.backend.save_preferences(preferences)
        self.status.setText("Settings saved. Connect Gmail to verify the selected OAuth client.")
        self.connection.setText("Gmail: settings updated; connect to verify.")
        await self._refresh_ai_status()

    def _request_save_key(self, key: SecretStr) -> None:
        self.start(lambda: self._save_key(key), cancellable=False)

    async def _save_key(self, key: SecretStr) -> None:
        await self.backend.save_key(key)
        self.status.setText("Groq key saved in the OS credential store.")
        await self._refresh_ai_status()

    async def _remove_key(self) -> None:
        await self.backend.remove_key()
        self.status.setText("Groq key removed from the OS credential store.")
        await self._refresh_ai_status()

    def _show_local_status(self, status: SetupStatus) -> None:
        text = {
            SetupState.READY: (
                "Ready: Qwen3-4B. About 15 seconds per email on a suitable GPU; CPU takes longer."
            ),
            SetupState.NOT_SET_UP: "Local AI is not set up. Download about 2.6 GB to use it.",
            SetupState.DAMAGED: "Local AI files changed or are missing. Run setup to repair them.",
            SetupState.UNSUPPORTED: "Local AI is not supported on this computer.",
        }[status.state]
        self.settings_dialog.preferences_panel.local_status.setText(text)

    async def _open_local_setup(self) -> None:
        manifest = manifest_for()
        if manifest is None:
            self._show_local_status(SetupStatus(SetupState.UNSUPPORTED))
            return
        box = QMessageBox(self.settings_dialog)
        box.setObjectName("localSetupConfirmation")
        box.setWindowTitle("Set up local AI")
        box.setTextFormat(Qt.TextFormat.PlainText)
        memory = await asyncio.to_thread(total_memory_bytes)
        note = memory_note(assess(memory, None))
        disclosure = setup_lines(manifest) + (
            "Measured with 16 GB of memory: about 15 seconds per email with a suitable GPU, "
            "about 30 seconds on CPU. Timing varies with this computer and the email.",
        )
        box.setText("\n\n".join(disclosure + ((note,) if note else ())))
        box.setDetailedText(local_notices())
        download = box.addButton("Download and set up", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
        box.buttonClicked.connect(
            lambda button: self.start(self._setup_local_ai) if button is download else None
        )
        self._local_setup_box = box
        self.settings_dialog.dialog_guard.show_dialog(box)

    def _local_setup_progress(self, progress: SetupProgress) -> None:
        text = (
            f"Local AI: {progress.stage.value}, "
            f"{progress.done_bytes / 1e6:.0f} of {progress.total_bytes / 1e6:.0f} MB. "
            "Cancel stops setup; the next attempt resumes the download."
        )
        self.settings_dialog.preferences_panel.local_status.setText(text)
        self.status.setText(text)

    async def _setup_local_ai(self) -> None:
        try:
            status = await self.backend.setup_local_ai(self._local_setup_progress)
        except LocalSetupError as exc:
            self.settings_dialog.preferences_panel.local_status.setText(str(exc))
            self.status.setText(str(exc))
            return
        self._show_local_status(status)
        self.status.setText("Local AI is ready. Save On this computer as your email analysis mode.")

    async def _remove_local_ai(self) -> None:
        await self.backend.remove_local_ai()
        self._show_local_status(await self.backend.local_ai_status())
        self.status.setText(
            "Local AI files removed. Saved briefs and your writing remain available."
        )

    async def _revoke_consent(self) -> None:
        count = await self.backend.revoke_consent()
        await self._show_auto_send()
        self.status.setText(
            f"AI consent revoked for briefs, drafting, planning and breakdown ({count} consent "
            "records). Forewit asks again before local analysis or sending anything."
        )
        await self._refresh_owner_consents()

    def _request_revoke_consent(self) -> None:
        active = [
            task
            for task in (self.task, self._local_run, self._drafting_task, self._planning_task)
            if task is not None and not task.done()
        ]
        if not active:
            self.start(self._revoke_consent, cancellable=False)
            return
        self.cancel()
        self._cancel_drafting()
        self._cancel_planning()

        async def after_stop() -> None:
            await asyncio.gather(*active, return_exceptions=True)
            if not self._closing:
                self.start(self._revoke_consent, cancellable=False)

        task = asyncio.create_task(after_stop())
        self._calendar_reads.add(task)
        task.add_done_callback(self._calendar_reads.discard)

    async def _refresh_ai_status(self) -> None:
        try:
            self.ai.setText(await self.backend.ai_status())
            self._ai_ready = await self.backend.drafting_ready()
            self.draft_editor.set_ai_ready(self._ai_ready)
        except Exception as exc:
            log_failure(exc)
            self.ai.setText("AI: configuration or secure key store unavailable.")
            self._ai_ready = False
            self.draft_editor.set_ai_ready(False)
            if not self.settings_dialog.isVisible():  # The AI line is in Settings.
                self.status.setText(self.ai.text())
        self._set_breakdown_access()
        await self._refresh_owner_consents()

    async def _refresh_owner_consents(self) -> None:
        """Settings' line of active owner consents. It reads the database, which the AI
        line doesn't need: without open storage only this line is left empty."""
        try:
            line = owner_consents_text(await self.backend.owner_consents())
        except Exception as exc:
            log_failure(exc)
            line = ""
        self.settings_dialog.set_owner_consents(line)

    async def initialize(self) -> None:
        """Load what is saved, then check the saved Google session. Google sign-in shows in
        the sidebar once that check is over, however it ended."""
        try:
            await self._load_and_connect()
        finally:
            self.connect_button.setVisible(self._account_email is None)

    async def _load_and_connect(self) -> None:
        try:
            saved = await self.backend.load_saved()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_failure(exc)
            self.connection.setText("Gmail: waiting for local storage.")
            self.ai.setText("AI: waiting for local storage.")
            self.status.setText(
                "Saved data could not be opened. The database may be newer than this app or "
                "unreadable. Use the latest Forewit, check disk access, then Retry loading "
                "saved data. Do not delete your database."
            )
            self.workspace.clear("Saved brief unavailable until local storage can be opened.")
            return
        self._ready = True
        self.status.setText("Ready. Sync to review today's messages.")
        await self._load_owner_preferences()
        # The day the views below are built for, in the owner's zone (just applied): in the
        # system's zone it can already be tomorrow, and that midnight would go unnoticed.
        self._day = self._local_today()
        if saved is not None:
            await self._show_digest(saved)
        else:
            self.workspace.clear(
                "No saved brief yet. Connect Gmail, then sync and review your shortlist."
            )
        await self._refresh_actions()
        await self._refresh_drafts()
        await self._refresh_calendar()
        await self._refresh_ai_status()
        try:
            email = await self.backend.connect(silent_only=True)
        except AuthenticationRequiredError as exc:
            log_failure(exc)
            self.connection.setText("Gmail: session expired or missing. Connect Gmail to continue.")
        except ConfigurationError as exc:
            log_failure(exc)
            self.connection.setText("Gmail: " + configuration_guidance(exc))
        except Exception as exc:
            log_failure(exc)
            self.connection.setText("Gmail: offline or unavailable. Saved brief available locally.")
        else:
            self._set_account(email)
            self.connection.setText(f"Gmail: connected as {email}")
            await self._refresh_inbox(quiet=True)
            if self._account_email != email or self._cancel.is_set():
                return
            await self._load_calendar_access()
            await self._refresh_calendar()
            self._launch_soon()
            return
        # The Gmail line is in Settings: the status line says why Gmail isn't connected.
        self.status.setText(self.connection.text())

    def _launch_soon(self) -> None:
        """MailBrief has started and Gmail is connected: let the scheduler run the refresh the
        owner asked for on launch, once this operation has finished, so it isn't turned away
        as busy."""
        asyncio.get_running_loop().call_soon(self.scheduler.launched)

    def _sign_in_from_settings(self) -> None:
        """Settings' Sign in with Google signs in with the saved settings and closes
        Settings, so the window's status line and Cancel follow the sign-in. A change not
        yet saved there stops it, rather than being ignored or lost with the dialog."""
        if self.settings_dialog.has_unsaved_input():
            self.settings_dialog.status.setText(SIGN_IN_UNSAVED)
            return
        if self.start(self._connect):
            self.settings_dialog.reject()

    async def _connect(self) -> None:
        origin = self.workspace.current_page()
        self.status.setText("Connecting to Gmail. Complete sign-in in your browser.")
        email = await self.backend.connect(silent_only=False)
        self._set_account(email)
        self.connection.setText(f"Gmail: connected as {email}")
        self.inbox_panel.clear()
        if origin == "today":
            self._show_page_unless_moved(origin, "inbox")
        await self._refresh_inbox()
        if self._account_email != email or self._cancel.is_set():
            return
        await self._load_calendar_access()
        await self._refresh_calendar()
        if self._calendar_allowed:
            await self._sync_calendar(quiet=True)
        await self._show_auto_send()  # The permission shown is the connected account's.
        await self._reload_history()  # The new account's missed days.
        self._launch_soon()  # Only the first connection of a start counts as the launch.

    async def _disconnect(self) -> None:
        await self.backend.disconnect()
        self._set_account(None)
        self.inbox_panel.clear()
        self.workspace.header.set_alert("")
        self.connection.setText("Gmail: disconnected")
        self.status.setText("Local credentials removed. Saved briefs remain on this device.")
        self._calendar_allowed = None
        await self._refresh_calendar()  # Its Google events went with the sign-in.
        await self._show_auto_send()

    async def _load_inbox(self, offset: int = 0, *, select: str | None = None) -> None:
        if self._account_email is None:
            self.inbox_panel.clear()
            return
        self.inbox_panel.zone = self.zone
        self.inbox_panel.show_page(
            await self.backend.inbox_messages(self._account_email, offset), select=select
        )

    async def _set_wanted(self, message_id: str, wanted: bool) -> None:
        """Mark or unmark an Inbox message as one that should have been in a brief (ADR 0020),
        then show the same page with it still selected."""
        if self._account_email is None:
            self.inbox_panel.clear()
            return
        await self.backend.set_wanted(self._account_email, message_id, wanted)
        page = self.inbox_panel.page
        self.inbox_panel.show_page(
            await self.backend.inbox_messages(
                self._account_email,
                0 if page is None else page.offset,
                query=page.query if page else "",
            ),
            select=message_id,
        )
        self.status.setText(
            "Marked: Forewit counts this when ranking its sender's mail."
            if wanted
            else "Mark removed."
        )

    async def _load_more_inbox(self) -> None:
        await self._refresh_inbox(load_more=True)

    async def _refresh_inbox(
        self,
        *,
        quiet: bool = False,
        load_more: bool = False,
        query: str | None = None,
    ) -> None:
        previous_status = self.status.text()
        email = self._account_email
        if email is None:
            self.status.setText("Sign in with Google to refresh your Inbox.")
            return
        current = self.inbox_panel.page
        if query is None:
            query = current.query if current is not None and not quiet else ""
        show = not (quiet and current is not None and current.query)
        if show and not load_more and not query:
            await self._load_inbox()
        self.inbox_panel.set_busy(True)
        self.status.setText(
            "Loading more mail…"
            if load_more
            else "Searching all mail…"
            if query
            else "Loading recent mail…"
        )
        try:
            page = await self.backend.browse_inbox(
                email, self._cancel, load_more=load_more, query=query
            )
        except (ConfigurationError, AuthenticationRequiredError) as exc:
            self._set_account(None)
            self._calendar_allowed = None
            self._read_calendar()
            guidance = (
                configuration_guidance(exc)
                if isinstance(exc, ConfigurationError)
                else ("Sign in with Google to continue.")
            )
            self.inbox_panel.clear(guidance)
            self.workspace.header.set_alert("")
            self.connection.setText("Gmail: " + guidance)
            self.status.setText(guidance)
            return
        except ProviderError as exc:
            log_failure(exc)
            self.status.setText(
                "Couldn't load mail. Showing saved messages. Retry, or Refresh to restart."
            )
            self.workspace.header.set_alert(INBOX_INCOMPLETE, self.status.text())
            return
        if email != self._account_email or self._cancel.is_set():
            return
        if show:
            self.inbox_panel.show_page(page)
        if page.error_code:
            text = "Some messages couldn't be read. Retry this page."
            self.workspace.header.set_alert(INBOX_INCOMPLETE, text)
            self.status.setText(previous_status if quiet else text)
        else:
            self.workspace.header.set_alert("")
            self.status.setText(
                previous_status if quiet else f"{len(page.messages)} messages loaded."
            )

    # Saved briefs by day. Opening one needs no connection; briefing a past day is the
    # owner's explicit choice, one day at a time, for the connected account.

    async def _load_history(self) -> None:
        stamp = self._navigation_stamp()
        email = self._account_email
        briefs = await self.backend.list_briefs()
        missed = await self.backend.missed_days(email) if email is not None else ()
        today = self.now().astimezone(self.zone).date()
        if self._navigation_current(stamp):
            self.history_panel.configure(briefs, missed, email, today)

    def _request_history_preview(self, email: str, day: date) -> None:
        self._history_preview_read += 1
        read_id = self._history_preview_read
        stamp = self._navigation_stamp()

        async def read() -> None:
            try:
                digest = await self.backend.load_brief(email, day)
                if (
                    digest is not None
                    and self._navigation_current(stamp)
                    and read_id == self._history_preview_read
                ):
                    self.history_panel.show_preview(digest)
            except Exception as exc:
                log_failure(exc)

        task = asyncio.get_running_loop().create_task(read())
        self._draft_reads.add(task)
        task.add_done_callback(self._draft_reads.discard)

    async def _reload_history(self) -> None:
        """Reload the Briefs page when it shows. The page is only a view: when it can't be
        read, it stays as it was and the status line says so."""
        if self.workspace.current_page() != "briefs":
            return
        try:
            await self._load_history()
        except Exception as exc:
            self._note_not_refreshed(exc)

    def _show_page_unless_moved(self, origin: str, key: str) -> bool:
        """Show ``key`` once a load finishes, unless the owner moved from ``origin``, the
        page shown when it was requested, in the meantime; returns whether it did."""
        if self.workspace.current_page() != origin:
            return False
        self._show_page(key)
        return True

    async def _open_history(self) -> None:
        origin = self.workspace.current_page()
        stamp = self._navigation_stamp()
        await self._load_history()
        if self._navigation_current(stamp) and self._show_page_unless_moved(origin, "briefs"):
            self.status.setText("Open a saved brief, or brief a missed day.")

    def _request_open_brief(self, account_email: str, local_date: date) -> None:
        self._navigate(BriefRoute(account_email=account_email, day=local_date))

    async def _show_brief(
        self, account_email: str, local_date: date, stamp: NavigationStamp | None = None
    ) -> None:
        stamp = self._navigation_stamp() if stamp is None else stamp
        origin = self.workspace.current_page()
        digest = await self.backend.load_brief(account_email, local_date)
        if not self._navigation_current(stamp):
            return
        if digest is None:
            self.status.setText("That brief is no longer saved.")
            return
        if not await self._view(digest, origin, stamp=stamp):
            return
        self.status.setText(
            f"Showing the brief for {day_text(local_date, today=self._local_today())}."
        )

    async def _view(
        self,
        digest: DailyDigest,
        origin: str | None = None,
        *,
        stamp: NavigationStamp | None = None,
    ) -> bool:
        """Show a brief; the banner appears unless it is the latest. Today shows it unless
        the owner moved from ``origin`` (by default, the page shown now) while it loaded."""
        origin = self.workspace.current_page() if origin is None else origin
        latest = await self.backend.load_saved()
        if stamp is not None and not self._navigation_current(stamp):
            return False
        identity = (digest.account_id, digest.local_date)
        is_latest = latest is not None and (latest.account_id, latest.local_date) == identity
        await self._show_digest(digest, stamp=stamp)
        if stamp is not None and not self._navigation_current(stamp):
            return False
        self._set_shown(None if is_latest else identity)
        self._show_page_unless_moved(origin, "mail_current")
        return True

    async def _back_to_latest(self) -> None:
        origin = self.workspace.current_page()
        self._set_shown(None)
        await self._reload_brief()
        self._show_page_unless_moved(origin, "mail_current")
        self.status.setText("Showing the latest brief.")

    def _request_brief_day(self, local_date: date) -> None:
        if self._account_email is None:
            self.history_panel.status.setText(NEEDS_CONNECTION)
            return
        self._start_brief(local_date)

    def _request_generate(self) -> None:
        self._start_brief(None)

    def _start_brief(self, local_date: date | None) -> None:
        if self._email_analysis_mode is AnalysisMode.LOCAL:
            if not self._start_local_run(lambda cancel: self._generate(local_date, cancel=cancel)):
                self.status.setText(
                    "Local analysis is already running. Stop it before another brief."
                )
        else:
            self.start(lambda: self._generate(local_date))

    async def _generate(
        self, local_date: date | None = None, *, cancel: asyncio.Event | None = None
    ) -> None:
        """Brief today (Sync and review), or a past day chosen on the Briefs page. However
        it ends, the next automatic run is an interval later (ADR 0017)."""
        self._synced_at = None  # Until this run's review opens.
        try:
            await self._generate_brief(local_date, cancel=cancel)
        finally:
            self.scheduler.note_run(self.now())

    async def _generate_brief(
        self, local_date: date | None = None, *, cancel: asyncio.Event | None = None
    ) -> None:
        origin = self.workspace.current_page()
        self._offer_undo()  # A new brief replaces the suggestions that Undo would refer to.
        day = (
            "today's Inbox"
            if local_date is None
            else f"the Inbox for {day_text(local_date, today=self._local_today())}"
        )
        self.status.setText(f"Syncing {day}…")
        try:
            result = await self.backend.generate(
                self, self, cancel or self._cancel, self._progress, local_date=local_date
            )
        except ConfigurationError as exc:
            if "MAILBRIEF_GROQ_MODEL" not in str(exc):
                raise
            log_failure(exc)
            guidance = configuration_guidance(exc)
            self.ai.setText("AI: " + guidance)
            self.status.setText(
                "No new task suggestions were generated. The brief's Inbox check did not run. "
                "The displayed saved brief is unchanged. "
                + guidance
                + " Then retry Sync and review."
            )
            return
        if result.sync.status in (SyncStatus.COMPLETE, SyncStatus.PARTIAL):
            self._stamp_checked()
        match result.status:
            case BriefStatus.SAVED:
                digest = result.digest
                assert digest is not None  # A saved result always carries its digest.
                if self._local_running():
                    identity = (digest.account_id, digest.local_date)
                    if (
                        local_date is not None
                        and self.workspace.current_page() == origin
                        and not self._inline_draft_open()
                    ):
                        await self._view(digest, origin)
                    elif self._shown == identity or (self._shown is None and local_date is None):
                        await self._show_digest(digest, defer_if_writing=True)
                    await self._reload_history()
                elif local_date is None:
                    if self._shown is None:
                        await self._show_digest(digest, defer_if_writing=True)
                    else:
                        await self._reload_brief()
                else:
                    await self._view(digest)
                self.status.setText(f"Brief saved ({digest.status.value.capitalize()}).")
                if digest.status is DigestStatus.EMPTY:
                    if result.sync.message_count == 0 and result.sync.status is SyncStatus.COMPLETE:
                        self.status.setText(f"No messages in {day}. Empty brief saved.")
                    else:
                        self.status.setText(
                            "No analyzed messages in this selection. Empty brief saved."
                        )
            case BriefStatus.CANCELLED:
                self.status.setText(_CANCELLED)
            case BriefStatus.CONSENT_DECLINED:
                self.status.setText("Transmission declined. No messages sent to AI in this run.")
            case BriefStatus.SYNC_FAILED:
                self.status.setText(_REFRESH_FAILED)
            case BriefStatus.ANALYSIS_FAILED:
                self.status.setText(_REFRESH_FAILED)
            case BriefStatus.READY_FOR_REVIEW:
                if (
                    result.ready == 0
                    and result.unrefreshed == 0
                    and result.error_code is None
                    and result.sync.status is SyncStatus.COMPLETE
                ):
                    self.status.setText(
                        "No eligible messages to analyze. The saved brief is unchanged."
                    )
                else:
                    self.status.setText(_REFRESH_FAILED)
            case _:
                assert_never(result.status)
        # A cancelled run's news is the cancellation; a partial count would invite misreading.
        threads = "" if result.status is BriefStatus.CANCELLED else thread_check_text(result.sync)
        if threads:
            self.status.setText(f"{self.status.text()} {threads}")
        if result.sync.overflow_count and result.status is not BriefStatus.CANCELLED:
            self.status.setText(
                f"{self.status.text()} {result.sync.overflow_notice} Use Sync and review."
            )
        if result.derivation == "failed":
            self.status.setText(
                self.status.text() + " Action updates need review. Reopen this brief to retry."
            )
        if result.proposals_created > 0:
            count = result.proposals_created
            noun = "update" if count == 1 else "updates"
            self.status.setText(f"{self.status.text()} Proposed {count} {noun} to your actions.")
        if result.error_code == "AUTH_REQUIRED" or result.sync.error_code == "AUTH_REQUIRED":
            self.connection.setText("Gmail: session expired. Connect Gmail, then retry.")
        for code in dict.fromkeys((result.error_code, result.sync.error_code)):
            if code:
                guidance = error_guidance(code)
                self.status.setText(self.status.text() + " " + guidance)
                if code.startswith("AI_"):
                    self.ai.setText("AI: " + guidance)
        if result.status is not BriefStatus.CANCELLED and self._calendar_allowed:
            await self._sync_calendar(quiet=True)  # Calendar follows Gmail (ADR 0019).
        if result.status is not BriefStatus.CANCELLED:
            await self._refresh_actions()  # Thread activity and proposals may have changed.
            await self._refresh_day()  # The thread check may have brought new replies.

    # Automatic refresh (ADR 0017): while MailBrief is open, on the owner's schedule. It has
    # no review, no consent question and no dialog; everything it says goes to the status line.

    def _dialog_open(self) -> bool:
        """Whether the owner is working in one of the window's dialogs, or is confirming a
        replacement on the Briefs page. An editor that sits in a page (the New task form, the
        Drafts page's or Today's draft editor) is not a dialog: see ``_editing_in_page``."""
        if (
            self.workspace.current_page() == "briefs"
            and not self.history_panel.confirm_panel.isHidden()
        ):
            return True
        return (self.data_dialog is not None and self.data_dialog.isVisible()) or any(
            widget.isVisible() and widget.isWindow()
            for widget in (
                self.settings_dialog,
                self.auto_send_dialog,
                self.cached_dialog,
                self.proposals_dialog,
                self.evidence_dialog,
                self.action_editor,
                self.projects_dialog,
                self.draft_editor,
                self.event_editor,
                self.google_event_dialog,
                self.planning_dialog,
                self.block_editor,
                self.hours_editor,
                self.block_picker,
                self.command_palette,
                self.capture_dialog,
                self.focus_dialog,
                self.capture_inbox,
                self.upcoming,
                self.weekly_review,
            )
        )

    def _editing_in_page(self) -> bool:
        """Whether the owner is typing in a draft editor that sits in a page (Drafts, or a
        reply on Today): text not yet sent to be saved, which autosave sends within moments.
        A refresh waits for that, but not for an editor that is merely open; the New task
        form keeps its input through one (only its Save waits)."""
        return self.draft_editor.embedded and self.draft_editor.dirty

    def _inline_draft_open(self) -> bool:
        return self.draft_editor.embedded and not self.draft_editor.isHidden()

    def _refresh_due(self) -> None:
        """The scheduler says a run is due: start one unless something is in the way.

        Another operation, or a dialog the owner is using, means try again a minute later; a
        disconnected Gmail means skip this one, and say so. Nothing opens.
        """
        if self._closing or not self._ready:
            return
        busy = (
            self._dialog_open()
            or self._editing_in_page()
            or (self.task is not None and not self.task.done())
            or self._local_running()
        )
        if busy:
            self.scheduler.retry_soon()
            return
        if self._account_email is None:
            self.status.setText(_REFRESH_DISCONNECTED)
            return
        started = (
            self._start_local_run(lambda cancel: self._automatic_refresh(cancel=cancel))
            if self._email_analysis_mode is AnalysisMode.LOCAL
            else self.start(self._automatic_refresh)
        )
        if not started:
            self.scheduler.retry_soon()

    async def _automatic_refresh(self, *, cancel: asyncio.Event | None = None) -> None:
        """One automatic run. However it ends, the next is an interval later."""
        self._automatic_active = True
        self._synced_at = None  # No review: its sync has just finished when it returns.
        self.status.setText(_AUTOMATIC + "checking Gmail…")
        try:
            await self._refresh_inbox(quiet=True)
            active_cancel = cancel or self._cancel
            if active_cancel.is_set() or self._account_email is None:
                return
            result = await self.backend.generate_automatic(active_cancel, self._progress)
            await self._automatic_finished(result)
        finally:
            self.scheduler.note_run(self.now())

    async def _automatic_finished(self, result: BriefRunResult) -> None:
        """Say what the run did, in the status line, and show what it saved."""
        log_automatic_run(result)
        stamp = f"{self.now().astimezone(self.zone):%H:%M}"
        if result.sync.status in (SyncStatus.COMPLETE, SyncStatus.PARTIAL):
            self._stamp_checked()
        match result.status:
            case BriefStatus.READY_FOR_REVIEW:
                # Either it only checked, because nothing may be sent or nothing is new, or it
                # saved nothing because the brief would have lost a carried message. When that
                # was a failure, its guidance follows below.
                found = _ready_text(result.ready)
                if result.needs_review:
                    found = needs_review_sentence(result.unrefreshed, result.ready)
                elif result.sync.overflow_count and not result.ready:
                    found = ""
                text = f"Checked Gmail at {stamp}. {found}".rstrip()
            case BriefStatus.SAVED:
                digest = result.digest
                assert digest is not None  # A saved result always carries its digest.
                analyzed = 0 if result.coverage is None else result.coverage.analyzed
                text = f"Automatic brief at {stamp}: " + (
                    f"analyzed {_count_messages(analyzed, new=True)}"
                    if analyzed
                    else "nothing new to analyze"
                )
                if result.deferred:
                    waiting = "waits" if result.deferred == 1 else "wait"
                    text += f"; {result.deferred} {waiting} for your review."
                else:
                    text += "."
                if result.derivation == "failed":
                    text += " Action updates need review. Reopen this brief to retry."
                if result.proposals_created > 0:
                    count = result.proposals_created
                    noun = "update" if count == 1 else "updates"
                    text += f" Proposed {count} {noun} to your actions."
                self._offer_undo()  # A new brief replaces the suggestions an Undo would refer to.
                # Never pull the owner away from a past brief they're reading.
                if self._shown is None:
                    await self._show_digest(digest, defer_if_writing=self._local_running())
            case BriefStatus.CANCELLED:
                text = "Automatic refresh cancelled."
            case BriefStatus.SYNC_FAILED:
                text = ""  # The guidance for its code, below, says what failed.
            case BriefStatus.ANALYSIS_FAILED:
                text = ""  # As above.
            case BriefStatus.CONSENT_DECLINED:
                text = ""  # An automatic run never asks, so this never ends one.
            case _:
                assert_never(result.status)
        if result.status is not BriefStatus.CANCELLED:
            if result.sync.overflow_count:
                text = f"{text} {result.sync.overflow_notice} Use Sync and review.".strip()
            for code in dict.fromkeys((result.error_code, result.sync.error_code)):
                if code:
                    guidance = error_guidance(code)
                    text = f"{text} {_AUTOMATIC}{guidance}".strip()
                    if code.startswith("AI_"):
                        self.ai.setText("AI: " + guidance)
            if "AUTH_REQUIRED" in (result.error_code, result.sync.error_code):
                self._set_account(None)  # Nothing more runs until the owner signs in again.
                self.connection.setText("Gmail: session expired. Connect Gmail, then retry.")
        self.status.setText(text)
        if result.status is not BriefStatus.CANCELLED:
            await self._refresh_actions()  # Thread activity and proposals may have changed.
        await self._reload_history()  # Today's brief may be new or changed.
        if (
            result.status is not BriefStatus.CANCELLED
            and self._calendar_allowed
            and self._account_email is not None
        ):
            await self._sync_calendar(quiet=True)  # Calendar follows Gmail (ADR 0019).

    async def _show_auto_send(self) -> None:
        """The automatic-analysis line in Settings, from the connected account's active
        consent; local data only."""
        panel = self.settings_dialog.preferences_panel
        if self._account_email is None:
            panel.set_auto_send(None, self.zone, connected=False, today=self._local_today())
            return
        try:
            status = await self.backend.auto_send_status(self._account_email)
        except Exception as exc:
            log_failure(exc)
            panel.set_auto_send(None, self.zone, unreadable=True, today=self._local_today())
            return
        panel.set_auto_send(status, self.zone, today=self._local_today())

    async def _open_auto_send(self) -> None:
        """Open the dialog on the connected account's permission; without an account or a
        consent there is none to change."""
        if self._account_email is None:
            self.settings_dialog.preferences_panel.set_auto_send(
                None, self.zone, connected=False, today=self._local_today()
            )
            self.status.setText(AUTO_DISCONNECTED)
            return
        status = await self.backend.auto_send_status(self._account_email)
        self.settings_dialog.preferences_panel.set_auto_send(
            status, self.zone, today=self._local_today()
        )
        if status is None:
            self.status.setText(NO_CONSENT)
            return
        self.auto_send_dialog.configure(status)
        self.dialog_guard.show_dialog(self.auto_send_dialog)

    def _request_set_auto_send(self, limit: int) -> None:
        if not self.start(lambda: self._set_auto_send(limit), cancellable=False):
            self.status.setText(_BUSY)

    async def _set_auto_send(self, limit: int) -> None:
        status = await self.backend.set_auto_send(limit, self._account_email)
        self.settings_dialog.preferences_panel.set_auto_send(
            status, self.zone, connected=self._account_email is not None, today=self._local_today()
        )
        if status is None or status.limit == 0:
            self.status.setText("Automatic analysis is off. Every run asks you first.")
        else:
            self.status.setText(
                f"Automatic runs may now send up to {_count_messages(status.limit)} without asking."
            )

    def _progress(self, progress: SyncProgress) -> None:
        if (
            progress.ready_brief is not None
            and progress.pending_count is not None
            and not self._inline_draft_open()
            and (
                self._shown == (progress.ready_brief.account_id, progress.ready_brief.local_date)
                or (self._shown is None and progress.ready_brief.local_date == self._local_today())
            )
        ):
            self.workspace.show_progressive(
                progress.ready_brief,
                progress.pending_count,
                owner_zone=self.zone,
                today=self._local_today(),
            )
        if self._local_running() and self.task is not None and not self.task.done():
            return  # A foreground owner change keeps its own status message.
        if progress.detail is not None:
            self.status.setText(progress.detail)
            return
        self.status.setText(
            f"{progress.stage.value.capitalize()} · {progress.messages_fetched} messages · "
            f"{progress.ai_batches_completed} AI batches"
        )

    async def review(
        self,
        candidates: tuple[RankedMessage, ...],
        selected_ids: tuple[str, ...],
        *,
        blocked_ids: frozenset[str],
        outside_ids: frozenset[str],
        declined_ids: frozenset[str],
        limit: int,
    ) -> tuple[str, ...] | None:
        """Blocked messages are listed but can't be checked; at most ``limit`` can be.

        Replies in tracked threads that aren't in today's Inbox (``outside_ids``) are labelled
        as such and are otherwise like any other message. Messages the owner left out of an
        earlier review (``declined_ids``) start unchecked, with "you left this out earlier"."""
        self._synced_at = self.now()  # The sync has finished; the owner may take a while.
        if not candidates:
            return ()
        self._review = asyncio.get_running_loop().create_future()
        self._show_page("today")  # The run page, while the review waits.
        self._review_limit, self._review_blocked = limit, blocked_ids
        hint = _review_hint(limit)
        if displaced := sum(item.displaced for item in candidates):
            hint += (
                f" Outside brief: {displaced} high-ranked. Uncheck a saved message to make room."
            )
        self.review_hint.setText(hint)
        clear_list(self.shortlist)
        for ranked in candidates:
            message = ranked.message
            label = f"{message.sender.address} — {message.subject}"
            if ranked.displaced:
                label += " - outside brief"
            # What the shortlist's delegate paints; the item's text stays what is read.
            row = shortlist_row(
                ranked,
                blocked=message.provider_message_id in blocked_ids,
                outside=message.provider_message_id in outside_ids,
                declined=message.provider_message_id in declined_ids,
            )
            if message.provider_message_id in blocked_ids:
                # Not user-checkable and never given a check box, so neither a click nor
                # Space can select it.
                item = QListWidgetItem(f"{label} — excluded in Settings")
                item.setData(Qt.ItemDataRole.UserRole, message.provider_message_id)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                item.setToolTip(_EXCLUDED_TIP)
                item.setData(ROW_ROLE, row)
                self.shortlist.addItem(item)
                continue
            if message.provider_message_id in outside_ids:
                label = f"{label} — {OUTSIDE_REPLY_TEXT}"
            if message.provider_message_id in declined_ids:
                label = f"{label} — {DECLINED_TEXT}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, message.provider_message_id)
            item.setToolTip(
                f"Rank score: {ranked.score}\n"
                + ", ".join(reason_text(reason) for reason in ranked.reasons)
            )
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked
                if message.provider_message_id in selected_ids
                else Qt.CheckState.Unchecked
            )
            item.setData(ROW_ROLE, row)
            self.shortlist.addItem(item)
        self._fit_shortlist()
        self.review_panel.show()
        self.shortlist.setCurrentRow(0)
        self.shortlist.setFocus()
        self.status.setText("Review the shortlist before any message bodies are retrieved.")
        self._selection_changed()
        try:
            return await self._review
        finally:
            self.review_panel.hide()
            self._leave_run_page()

    def _fit_shortlist(self) -> None:
        """The shortlist is never taller than its rows, so a short list shows no empty box."""
        shortlist = self.shortlist
        rows = sum(shortlist.sizeHintForRow(number) for number in range(shortlist.count()))
        shortlist.setMaximumHeight(rows + 2 * shortlist.frameWidth())

    def _checked_ids(self) -> list[str]:
        """The checked messages; a blocked message never counts, even if checked."""
        selected: list[str] = []
        for index in range(self.shortlist.count()):
            item = self.shortlist.item(index)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                key = str(item.data(Qt.ItemDataRole.UserRole))
                if key not in self._review_blocked:
                    selected.append(key)
        return selected

    def _accept_review(self) -> None:
        if self._review is None or self._review.done():
            return
        selected = self._checked_ids()
        if not selected:
            # Continuing with nothing would save an empty brief over today's saved one.
            self.status.setText(_PICK_ONE)
            return
        if len(selected) > self._review_limit:
            self.status.setText(_too_many(self._review_limit))
            return
        self._review.set_result(tuple(selected))

    def _selection_changed(self) -> None:
        count = len(self._checked_ids())
        noun = "message" if count == 1 else "messages"
        self.review_button.setText(f"Co&ntinue with {count} selected {noun}")
        self.review_button.setEnabled(1 <= count <= self._review_limit)
        if count == 0:
            self.status.setText(_PICK_ONE)
        elif count > self._review_limit:
            self.status.setText(_too_many(self._review_limit))

    async def confirm(self, preview: TransmissionPreview) -> bool:
        self._consent = asyncio.get_running_loop().create_future()
        self._show_page("today")  # The run page, while the consent waits.
        self.disclosure.setText("\n\n".join(disclosure_lines(preview)))
        local = preview.provider_name == "local"
        self.consent_caption.setText("Permission" if local else "Step 2 of 2")
        self.consent_heading.setText(
            "Allow local email analysis" if local else "Approve sending to Groq"
        )
        self.approve_button.setText(
            "&Allow local email analysis" if local else "&Approve transmission to Groq"
        )
        self.consent_panel.show()
        self.decline_button.setFocus()
        self.status.setText(
            "Review the permission for analysis on this computer."
            if local
            else "Review what will be sent to Groq. Enable Zero Data Retention first."
        )
        try:
            return await self._consent
        finally:
            self.consent_panel.hide()
            self._leave_run_page()

    def _answer_consent(self, answer: bool) -> None:
        if self._consent is not None and not self._consent.done():
            self._consent.set_result(answer)

    def cancel(self) -> None:
        self._local_cancel.set()
        if (
            self._local_run is not None
            and not self._local_run.done()
            and not self._local_run.cancelling()
        ):
            self._local_run.cancel()
        if not self._cancellable:
            return
        self._cancel.set()
        if self.task is not None and not self.task.done() and not self.task.cancelling():
            self.task.cancel()

    def _unsaved_input(self) -> str | None:
        """What quitting now would throw away: the open dialog holding unsaved input. The
        draft editor isn't asked: closing saves its text."""
        if self.insights_page.has_unsaved_input():
            return "your Insights changes"
        for dialog, what in (
            (self.action_editor, "this action"),
            (self.event_editor, "this event"),
            (self.block_editor, "this scheduled time"),
            (self.hours_editor, "your working hours"),
            (self.scheduling_dialog, "your task scheduling review"),
            (self.settings_dialog, "Settings"),
            (self.capture_dialog, "this capture"),
            (self.breakdown_dialog, "this breakdown"),
        ):
            if (
                not dialog.isHidden() or getattr(dialog, "embedded", False)
            ) and dialog.has_unsaved_input():
                return what
        return None

    def ask_before_quitting(self) -> bool:
        """When quitting would lose unsaved input, ask first and return True: the quit
        waits for the answer. closeEvent calls this, for the window's own close button and
        for Cmd+Q and the Dock's Quit, which MailBriefApplication hands to the window."""
        if self._closing or self._quit_confirmed:
            return False
        unsaved = self._unsaved_input()
        if unsaved is None:
            return False
        box = self._quit_box
        if box is None:
            box = QMessageBox(self)
            box.setObjectName("quitConfirmation")
            box.setWindowTitle("Quit Forewit")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.addButton(
                button_label("Discard changes and quit"), QMessageBox.ButtonRole.DestructiveRole
            )
            box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
            box.buttonClicked.connect(
                lambda button: self._quit_answered(
                    box.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole
                )
            )
            self._quit_box = box
        box.setText(f"Quit and discard your unsaved changes to {unsaved}?")
        self.dialog_guard.show_dialog(box)  # Not modal: another quit only brings it back.
        return True

    def _quit_answered(self, discard: bool) -> None:
        if discard:
            self._quit_confirmed = True
            self.close()
        elif self.pending_restore is not None:
            # Kept, it would replace the database at some later quit the owner meant as a quit.
            self.pending_restore = None
            self.status.setText("Restore cancelled. Nothing was replaced.")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._shutdown_complete:
            event.accept()
            return
        event.ignore()  # Also defers QApplication.quit(), including Cmd+Q and Dock Quit.
        if self._closing or self.ask_before_quitting():
            return
        self._closing = True
        self.scheduler.stop()
        self.day_timer.stop()
        self.auto_send_dialog.reject()
        self.settings_dialog.reject()
        self.cached_dialog.reject()
        self.proposals_dialog.reject()
        self.evidence_dialog.clear()
        if self.data_dialog is not None:
            self.data_dialog.reject()
        self.projects_dialog.force_close()
        self.action_editor.force_close()  # Even mid-save; a Save during shutdown is refused.
        self.event_editor.force_close()
        self.block_editor.force_close()
        self.hours_editor.force_close()
        self.scheduling_dialog.force_close()
        self.block_picker.reject()
        self.google_event_dialog.reject()
        self._cancel_planning()
        self.planning_dialog.reject()
        self.command_palette.reject()
        self._cancel_drafting()
        final = (
            self.draft_editor.final_edit()
            if self.draft_editor.isVisible() or self.draft_editor.embedded
            else None
        )
        if final is not None:
            self._queue_autosave(final)  # shutdown() drains it before closing the database.
        self.draft_editor.force_close()
        self.cancel()
        self.closing.emit()

    async def shutdown(self) -> None:
        if self._shutdown_complete:
            return
        self.scheduler.stop()  # No timer outlives the window.
        self.cancel()
        try:
            await self.drain_capture()
            await self.drain_focus()
            local = self._local_run
            if local is not None:
                await asyncio.gather(local, return_exceptions=True)
            if self.task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await self.task
            await self._settle_breakdown()  # A preview or proposal left open at quit.
            for read in self._calendar_reads:
                read.cancel()
            await self.drain_calendar_reads()
            await self.scheduling_dialog.drain()
            await self.insights_page.drain()
            for read in tuple(self._draft_reads):
                read.cancel()
            await asyncio.gather(*self._draft_reads, return_exceptions=True)
            await self.draft_writes.drain()
            if self.appearance_writes is not None:
                await self.appearance_writes.drain()
            await self.workspace.backdrop_renders.drain()
        finally:
            try:
                await self.backend.close()
            finally:
                self._shutdown_complete = True
                self.close()
