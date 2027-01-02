"""Desktop composition; every operation owns and closes its provider/session resources."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.domain.actions import (
    Action,
    ActionEdit,
    ActionFilter,
    ActionProposal,
    DeadlineChange,
    StepEdit,
    TaskChoice,
    ThreadLink,
)
from mailbrief.domain.availability import UnscheduledTasks
from mailbrief.domain.breakdown import (
    BreakdownApplied,
    BreakdownEnding,
    BreakdownOptions,
    BreakdownOutcome,
    BreakdownProposal,
    KeptStep,
)
from mailbrief.domain.briefs import (
    AutoSendPermission,
    AutoSendStatus,
    BriefRunResult,
    TransmissionPreview,
)
from mailbrief.domain.cached_mail import (
    WANTED_WINDOW_DAYS,
    CachedAccount,
    CachedMailPage,
    InboxPage,
)
from mailbrief.domain.calendar_planning import PlanningOptions, PlanningOutcome
from mailbrief.domain.capture import CaptureRequest
from mailbrief.domain.day_plans import DayPlan, PlanTransfer
from mailbrief.domain.digests import DailyDigest, SavedBriefSummary, SyncProgress, SyncResult
from mailbrief.domain.drafting import DraftContextPart, DraftingOptions, DraftingOutcome
from mailbrief.domain.drafts import (
    Draft,
    DraftEdit,
    DraftKind,
    DraftSummary,
    DraftVersion,
    DraftVersionInfo,
)
from mailbrief.domain.events import (
    AppliedBatch,
    CalendarEvent,
    CalendarRange,
    EventChange,
    EventEdit,
)
from mailbrief.domain.evidence import TaskEvidence
from mailbrief.domain.google_calendar import CalendarSyncResult
from mailbrief.domain.messages import AccountIdentity, ProviderKind
from mailbrief.domain.preferences import AnalysisMode, OwnerPreferences, PreferencesEdit
from mailbrief.domain.projects import AreaEdit, LifeArea, Project, ProjectEdit
from mailbrief.domain.recurrence import RepeatEdit, RepeatRule
from mailbrief.domain.scheduling import (
    PlanningCandidatePage,
    PlanningResult,
    PlanningReview,
    PlanningUndo,
    SchedulingProposal,
    SchedulingRequest,
)
from mailbrief.domain.search import SearchHit, SearchKind, SearchResults
from mailbrief.domain.today import DaySummary
from mailbrief.domain.weekly_review import WeeklyReview, WeeklyReviewRecord
from mailbrief.domain.work_blocks import BlockSaved, BlockTime, WorkBlock
from mailbrief.domain.working_hours import HoursEdit, WorkingHours
from mailbrief.ports.calendar import CalendarNotAllowedError
from mailbrief.ports.errors import AuthenticationRequiredError, ProviderResponseError
from mailbrief.providers.analysis import analysis_provider
from mailbrief.providers.gcal.auth import forget_legacy_sign_in
from mailbrief.providers.gcal.errors import NOT_ALLOWED
from mailbrief.providers.gcal.factory import google_calendar
from mailbrief.providers.gmail.cache import GmailCredentialStore
from mailbrief.providers.gmail.factory import GmailBodies, gmail_auth, gmail_provider
from mailbrief.providers.gmail.oauth import DesktopClient
from mailbrief.providers.groq.credentials import GroqKeyStore
from mailbrief.providers.groq.factory import groq_provider
from mailbrief.providers.groq.provider import PRIVACY_NOTICE, PROVIDER_NAME
from mailbrief.providers.local.host import LocalModelHost
from mailbrief.providers.local.manifest import manifest_for
from mailbrief.services.actions import AcceptedInto, ActionService, DecisionSnapshot
from mailbrief.services.availability import AvailabilityService
from mailbrief.services.bodies import BodyService
from mailbrief.services.breakdown import BreakdownGate, BreakdownPlan, BreakdownService
from mailbrief.services.brief import (
    CONSENT_DISCLOSURE_VERSION,
    ConsentGate,
    NeverAsks,
    ShortlistGate,
    compose_brief,
    permission_preview,
)
from mailbrief.services.calendar import day_window, resolve_timezone
from mailbrief.services.calendar_planning import (
    CalendarPlanningService,
    PlanningGate,
    PreparedPlan,
)
from mailbrief.services.capture import CaptureService
from mailbrief.services.consent import auto_send_permission, set_auto_send
from mailbrief.services.day_plans import DayPlanService
from mailbrief.services.drafting import (
    DRAFTING_DISCLOSURE_VERSION,
    DRAFTING_SCOPE,
    DraftingGate,
    DraftingPlan,
    DraftingService,
)
from mailbrief.services.drafts import DraftService
from mailbrief.services.events import EventService
from mailbrief.services.evidence import task_evidence
from mailbrief.services.google_calendar import CalendarSyncService, forget_cache
from mailbrief.services.history import BriefHistory, check_brief_date
from mailbrief.services.inbox import InboxService
from mailbrief.services.local_setup import LocalSetup, SetupProgress, SetupStatus
from mailbrief.services.owner_consents import active_owner_uses
from mailbrief.services.preferences import (
    PreferencesService,
    PreferencesUnavailableError,
    effective_settings,
    owner_zone,
)
from mailbrief.services.projects import ProjectService
from mailbrief.services.proposals import ProposalService
from mailbrief.services.scheduling import SchedulingService
from mailbrief.services.search import SearchService, search_account
from mailbrief.services.sync import SyncService
from mailbrief.services.today import TodayService
from mailbrief.services.weekly_review import WeeklyReviewService
from mailbrief.services.work_blocks import WorkBlockService
from mailbrief.storage.database import Database
from mailbrief.storage.inbox_scan import InboxScanRepository
from mailbrief.storage.migrate import upgrade_database
from mailbrief.storage.repositories import (
    AccountRepository,
    ConsentRepository,
    DigestRepository,
    MessageRepository,
    OwnerConsentRepository,
    SyncRunRepository,
)
from mailbrief.storage.tables import AccountTable
from mailbrief.ui.insights_backend import InsightsBackend
from mailbrief.ui.preferences import DesktopPreferences, PreferencesStore

logger = logging.getLogger(__name__)


def _groq_key_saved() -> bool:
    """Whether a Groq API key is in the OS vault; it reads the vault, so call it off the Qt
    thread."""
    return GroqKeyStore().load() is not None


async def _gmail_account(session: AsyncSession, account_email: str) -> AccountTable | None:
    """The cached Gmail account with this address, if there is one."""
    return next(
        (
            account
            for account in await AccountRepository(session).list_all()
            if account.provider == ProviderKind.GMAIL.value
            and account.email_address == account_email
        ),
        None,
    )


@dataclass
class InboxBrowse:
    identifiers: set[str] = field(default_factory=set)
    continuation: str | None = field(default=None, repr=False)
    tokens: set[str] = field(default_factory=set, repr=False)
    has_more: bool = True
    error_code: str | None = None


class DesktopRuntime:
    """Use the same settings, vault, migrations and services as the diagnostic CLI.

    The owner's preferences are read for every operation that could send data, and
    unreadable preferences stop it (PreferencesUnavailableError) rather than fall back to
    defaults that would drop the owner's sender exclusions.
    """

    def __init__(self, database_path: Path) -> None:
        self._path = database_path
        self._database: Database | None = None
        self._calendar_allowed: bool | None = None  # From this start's Google sign-in.
        self._search_identity: AccountIdentity | None = None
        self._legacy_checked = False
        self._inbox_browse: dict[tuple[str, str], InboxBrowse] = {}
        self._inbox_generation = 0
        self._preferences = PreferencesStore(database_path.parent / "desktop-settings.json")
        local_folder = database_path.parent / "local-ai"
        self._local_host = LocalModelHost(
            LocalSetup(local_folder, manifest_for()), record=local_folder / "server.json"
        )

    async def load_saved(self) -> DailyDigest | None:
        if self._database is None:

            def initialize() -> Database:
                upgrade_database(self._path)
                return Database.from_path(self._path)

            initialization = asyncio.create_task(asyncio.to_thread(initialize))
            try:
                self._database = await asyncio.shield(initialization)
            except asyncio.CancelledError:
                # A worker-thread migration cannot be cancelled. Join it before shutdown
                # or a retry can touch the database, and release its newly created engine.
                database = await initialization
                await database.dispose()
                raise
        async with self._database.session() as session:
            return await BriefHistory(session).resume(await DigestRepository(session).get_latest())

    async def connect(self, *, silent_only: bool) -> str:
        settings = (await self.get_preferences()).settings()
        try:
            async with gmail_provider(settings, silent_only=silent_only) as provider:
                identity = await provider.connect()
                self._calendar_allowed = provider.calendar_allowed
        except AuthenticationRequiredError:
            await self._signed_out()  # Expired, revoked or never made: no Google data.
            raise
        await self._forget_legacy_calendar_sign_in()
        self._inbox_generation += 1
        self._inbox_browse.clear()
        self._search_identity = identity
        return identity.email_address

    async def _signed_out(self) -> None:
        """The one Google sign-in is gone, so its saved Google events go too: a schedule
        that can't be refreshed misleads (ADR 0018). A failure here is logged, never
        raised over the sign-in's own error."""
        self._search_identity = None
        self._inbox_generation += 1
        self._inbox_browse.clear()
        self._calendar_allowed = None
        if self._database is None:
            return
        try:
            async with self._storage().session() as session:
                await forget_cache(session)
        except Exception as exc:
            logger.info("Saved Google events not removed: %s", type(exc).__name__)

    async def disconnect(self) -> None:
        """Forget the one Google sign-in, so Gmail and Google Calendar both disconnect, and
        the saved Google events with it (ADR 0019)."""

        self._inbox_generation += 1
        self._inbox_browse.clear()

        def clear() -> None:
            GmailCredentialStore().clear()

        await asyncio.to_thread(clear)
        self._calendar_allowed = None
        try:  # The separate calendar sign-in ADR 0019 replaced, if one is still there.
            await asyncio.to_thread(forget_legacy_sign_in)
        except Exception as exc:
            logger.info("Old calendar sign-in not removed: %s", type(exc).__name__)
        if self._database is not None:
            async with self._storage().session() as session:
                await InboxScanRepository(session).clear()
                await forget_cache(session)

    async def ai_status(self) -> str:
        if self._database is not None:
            owner = await self.get_owner_preferences()
            if owner.analysis_mode is AnalysisMode.LOCAL:
                state = "Ready" if await self._local_host.available() else "Setup needed"
                return (
                    f"Email AI: on this computer. {state}; permission is checked for each run. "
                    "Drafting and calendar AI use Groq."
                )
        if not (await self.get_preferences()).groq_model:
            return "AI: choose a Structured Outputs model in Settings."
        if not await asyncio.to_thread(_groq_key_saved):
            return "AI: key missing. Add a Groq API key in Settings."
        drafting = ""
        if self._database is not None:
            async with self._database.session() as session:
                consent = await OwnerConsentRepository(session).get_active(
                    "groq", DRAFTING_SCOPE, DRAFTING_DISCLOSURE_VERSION
                )
            drafting = (
                " Drafting consent given."
                if consent is not None
                else " Drafting asks for consent first."
            )
        return "AI: configured. Transmission requires your approval." + drafting

    async def drafting_ready(self) -> bool:
        """Whether AI drafting can be offered: a model is chosen and a Groq key is saved."""
        if not (await self.get_preferences()).groq_model:
            return False
        return await asyncio.to_thread(_groq_key_saved)

    async def generate(
        self,
        gate: ConsentGate,
        review: ShortlistGate,
        cancel: asyncio.Event,
        progress: Callable[[SyncProgress], None],
        local_date: date | None = None,
    ) -> BriefRunResult:
        """Brief today, or ``local_date``: one of the previous seven days, checked before any
        provider is built. BriefService checks it again."""
        return await self._brief(
            gate=gate,
            review=review,
            cancel=cancel,
            progress=progress,
            local_date=local_date,
            automatic=False,
        )

    async def generate_automatic(
        self, cancel: asyncio.Event, progress: Callable[[SyncProgress], None]
    ) -> BriefRunResult:
        """One automatic run for today (ADR 0017): no review, no consent question and no past
        day. It syncs, checks threads and ranks; only the automatic-analysis permission on the
        active consent lets it send anything, and without one it reports how many messages
        are ready to review."""
        return await self._brief(
            gate=NeverAsks(),
            review=None,
            cancel=cancel,
            progress=progress,
            local_date=None,
            automatic=True,
        )

    async def _brief(
        self,
        *,
        gate: ConsentGate,
        review: ShortlistGate | None,
        cancel: asyncio.Event,
        progress: Callable[[SyncProgress], None],
        local_date: date | None,
        automatic: bool,
    ) -> BriefRunResult:
        preferences = await self.get_owner_preferences()
        settings = await self._settings(preferences)
        if preferences.analysis_mode is AnalysisMode.LOCAL:
            settings.require_local_ai()
        zone = owner_zone(preferences)
        if local_date is not None:
            check_brief_date(local_date, datetime.now(UTC).astimezone(zone).date())
        async with (
            gmail_provider(settings, silent_only=True) as provider,
            analysis_provider(
                settings,
                preferences,
                folder=self._path.parent / "local-ai",
                host=self._local_host,
                cloud=groq_provider,
            ) as ai,
            self._storage().session() as session,
        ):
            service = compose_brief(
                session, provider, ai, settings, consent_gate=gate, preferences=preferences
            )
            return await service.generate(
                tz_key=zone.key,
                cancel=cancel,
                progress=progress,
                shortlist_gate=review,
                shortlist_limit=preferences.shortlist_limit,
                excluded_senders=preferences.excluded_senders,
                important_senders=preferences.important_senders,
                local_date=local_date,
                automatic=automatic,
            )

    # The automatic-analysis permission (ADR 0017) lives on the active consent. Reading and
    # changing it needs no Gmail and no AI.

    async def auto_send_status(self, account_email: str | None) -> AutoSendStatus | None:
        """The connected account's permission and the disclosure it rests on; None when that
        account has no active consent yet, so there is nothing to allow."""
        async with self._storage().session() as session:
            permission = await auto_send_permission(
                session,
                account_email,
                provider=PROVIDER_NAME,
                version=CONSENT_DISCLOSURE_VERSION,
            )
        return None if permission is None else await self._auto_send_status(permission)

    async def set_auto_send(self, limit: int, account_email: str | None) -> AutoSendStatus | None:
        """Allow automatic runs to send up to ``limit`` of the connected account's messages
        without asking; 0 turns it off for every account. Raises ConfigurationError (a static
        message) when a limit above 0 has no active consent to rest on. None when the
        account has no active consent."""
        async with self._storage().session() as session:
            permission = await set_auto_send(
                session,
                limit,
                account_email,
                provider=PROVIDER_NAME,
                version=CONSENT_DISCLOSURE_VERSION,
            )
        return None if permission is None else await self._auto_send_status(permission)

    async def _auto_send_status(self, permission: AutoSendPermission) -> AutoSendStatus:
        """The permission with what one automatic run would send: the chosen model and body
        limit, from settings that can be read even when the saved preferences can't."""
        try:
            settings = await self._settings(await self.get_owner_preferences())
        except PreferencesUnavailableError:
            settings = (await self.get_preferences()).settings()
        model = (settings.groq_model or "").strip() or "the model chosen in Settings"
        preview: TransmissionPreview = permission_preview(
            max(permission.limit, 1),
            provider_name=PROVIDER_NAME,
            model_name=model,
            body_character_limit=settings.ai_body_character_limit,
            privacy_notice=PRIVACY_NOTICE,
        )
        return AutoSendStatus(**permission.model_dump(), disclosure=preview)

    # Saved briefs by day (M8 Part 3). Reading them needs no Gmail or AI.

    async def list_briefs(self) -> tuple[SavedBriefSummary, ...]:
        async with self._storage().session() as session:
            return await BriefHistory(session).list_saved()

    async def load_brief(self, account_email: str, local_date: date) -> DailyDigest | None:
        async with self._storage().session() as session:
            return await BriefHistory(session).get(account_email, local_date)

    async def missed_days(self, account_email: str) -> tuple[date, ...]:
        """The previous seven days in the owner's zone without a brief for the account.

        Listing only displays, so unreadable preferences fall back to the system zone.
        """
        try:
            zone = owner_zone(await self.get_owner_preferences())
        except PreferencesUnavailableError:
            zone = resolve_timezone(None)
        today = datetime.now(UTC).astimezone(zone).date()
        async with self._storage().session() as session:
            return await BriefHistory(session).missed_days(account_email, today)

    async def get_preferences(self) -> DesktopPreferences:
        return await asyncio.to_thread(self._preferences.load)

    async def _settings(self, preferences: OwnerPreferences) -> Settings:
        """Device settings with the saved AI limits where no MAILBRIEF_* variable is set."""
        return effective_settings((await self.get_preferences()).settings(), preferences)

    # The owner's preferences (ADR 0014) live in the database, shared with the CLI.

    async def get_owner_preferences(self) -> OwnerPreferences:
        async with self._storage().session() as session:
            return await PreferencesService(session).get()

    async def save_owner_preferences(
        self, edit: PreferencesEdit, revision: int
    ) -> OwnerPreferences:
        async with self._storage().session() as session:
            saved = await PreferencesService(session).save(edit, revision)
        await self._stop_local_model()
        return saved

    async def reset_owner_preferences(self) -> OwnerPreferences:
        async with self._storage().session() as session:
            saved = await PreferencesService(session).reset()
        await self._stop_local_model()
        return saved

    async def _stop_local_model(self) -> None:
        await self._local_host.close()
        folder = self._path.parent / "local-ai"
        self._local_host = LocalModelHost(
            LocalSetup(folder, manifest_for()), record=folder / "server.json"
        )

    def _local_setup(self) -> LocalSetup:
        return LocalSetup(self._path.parent / "local-ai", manifest_for())

    async def local_ai_status(self) -> SetupStatus:
        return await self._local_setup().status()

    async def setup_local_ai(self, progress: Callable[[SetupProgress], None]) -> SetupStatus:
        Settings().require_local_ai()
        await self._stop_local_model()
        return await self._local_setup().setup(progress)

    async def remove_local_ai(self) -> None:
        await self._stop_local_model()
        await self._local_setup().remove()

    async def cached_accounts(self) -> tuple[CachedAccount, ...]:
        if self._database is None:
            raise RuntimeError("Desktop storage is not initialized.")
        async with self._database.session() as session:
            accounts = await AccountRepository(session).list_all()
            return tuple(
                CachedAccount(
                    account_id=account.id,
                    email_address=account.email_address,
                    last_sync_at_utc=account.last_sync_at_utc,
                )
                for account in accounts
                if account.provider == ProviderKind.GMAIL.value
            )

    async def sync_inbox(
        self, cancel: asyncio.Event, progress: Callable[[SyncProgress], None]
    ) -> SyncResult:
        settings = (await self.get_preferences()).settings()
        async with (
            gmail_provider(settings, silent_only=True) as provider,
            self._storage().session() as session,
        ):
            identity = await provider.connect()
            accounts = AccountRepository(session)
            account = await accounts.upsert(identity)
            await session.commit()
            return await SyncService(
                provider=provider,
                message_repo=MessageRepository(session),
                sync_run_repo=SyncRunRepository(session),
                account_repo=accounts,
            ).sync_inbox(
                reader=provider,
                account_id=account.id,
                account_identity=identity.email_address,
                cancel=cancel,
                progress=progress,
            )

    def reset_inbox_browsing(self) -> None:
        """Forget cursors and result IDs after saved cache data changes."""
        self._inbox_generation += 1
        self._inbox_browse.clear()

    async def browse_inbox(
        self,
        account_email: str,
        cancel: asyncio.Event,
        *,
        load_more: bool = False,
        query: str = "",
    ) -> InboxPage:
        """One metadata page. Commit before advancing the in-memory browsing cursor."""
        query = query.strip()
        if len(query) > 1000:
            raise ValueError("Mail search is limited to 1,000 characters.")
        key = (account_email, query)
        previous = self._inbox_browse.get(key)
        if load_more and previous is not None and not previous.has_more:
            return await self.inbox_messages(account_email, query=query)
        state = InboxBrowse(
            identifiers=set(previous.identifiers)
            if previous and (load_more or not query)
            else set(),
            continuation=previous.continuation if load_more and previous else None,
            tokens=set(previous.tokens) if load_more and previous else set(),
        )
        generation = self._inbox_generation
        settings = (await self.get_preferences()).settings()
        try:
            async with (
                gmail_provider(settings, silent_only=True) as provider,
                self._storage().session() as session,
            ):
                identity = await provider.connect()
                if identity.email_address != account_email:
                    raise AuthenticationRequiredError(
                        "The connected Gmail account changed. Sign in again."
                    )
                account = await AccountRepository(session).upsert(identity)
                await session.commit()
                page = await InboxService(session, provider).load_page(
                    account.id,
                    cancel,
                    continuation=state.continuation,
                    page_size=100 if load_more and state.continuation is not None else 50,
                    query=query,
                )
        except AuthenticationRequiredError:
            await self._signed_out()
            raise
        if generation != self._inbox_generation or cancel.is_set():
            raise asyncio.CancelledError
        if page.failed and not page.messages:
            raise ProviderResponseError("Gmail couldn't read this message page. Retry the page.")
        if page.continuation is not None and page.continuation in state.tokens:
            raise ProviderResponseError("Gmail repeated a pagination cursor. Refresh to restart.")
        state.identifiers.update(message.provider_message_id for message in page.messages)
        state.identifiers.difference_update(page.discarded_ids)
        if page.failed:
            # Retry this page rather than skip IDs whose metadata could not be read.
            state.error_code = "METADATA_ITEMS_FAILED"
        else:
            state.continuation = page.continuation
            state.has_more = page.continuation is not None
            if page.continuation is not None:
                state.tokens.add(page.continuation)
        self._inbox_browse[key] = state
        result = await self.inbox_messages(account_email, query=query)
        if generation != self._inbox_generation or cancel.is_set():
            raise asyncio.CancelledError
        if query:
            # Only Inbox and the active search need pagination history. Publish the new
            # snapshot before dropping older search state, so failed reads remain retryable.
            for saved_key in tuple(self._inbox_browse):
                if saved_key[0] == account_email and saved_key[1] and saved_key != key:
                    del self._inbox_browse[saved_key]
        return result

    async def inbox_messages(
        self, account_email: str, offset: int = 0, *, query: str = "", cached_page: bool = False
    ) -> InboxPage:
        """Read displayed results, or a full 100-row cache page for palette navigation."""
        async with self._storage().session() as session:
            account = await _gmail_account(session, account_email)
            if account is None:
                return InboxPage(account_email=account_email)
            messages = MessageRepository(session)
            state = (
                self._inbox_browse.get((account_email, query))
                if offset == 0 and not cached_page
                else None
            )
            if state is not None:
                rows = await messages.get_by_provider_ids(account.id, state.identifiers)
                rows = [row for row in rows if query or row.is_in_inbox]
                rows.sort(key=lambda row: (-row.received_at_utc.timestamp(), row.id))
                more = state.has_more
            else:
                rows, more = await messages.get_inbox_page(
                    account.id, offset, page_size=50 if offset == 0 and not cached_page else 100
                )
                if query:
                    rows = []
                if offset == 0:
                    more = True  # Remote availability is unknown until a bounded request.
                if not query and (offset > 0 or cached_page):
                    # A palette jump loads an older cached page. Retain those rows when
                    # the owner subsequently continues remote browsing.
                    browsing = self._inbox_browse.setdefault((account_email, ""), InboxBrowse())
                    browsing.identifiers.update(row.provider_message_id for row in rows)
                    more = browsing.has_more
            since = datetime.now(UTC) - timedelta(days=WANTED_WINDOW_DAYS)
            return InboxPage(
                account_email=account_email,
                offset=offset,
                has_more=more,
                query=query,
                cached=state is None,
                error_code=state.error_code if state else None,
                total=len(rows) if query else await messages.count_inbox(account.id),
                messages=tuple(
                    MessageRepository.to_domain(
                        row, account.provider_account_id, ProviderKind.GMAIL
                    )
                    for row in rows
                ),
                wanted_ids=frozenset(
                    row.provider_message_id for row in rows if row.review_wanted_at_utc
                ),
                wanted_recently=await messages.count_wanted(account.id, since),
            )

    async def search(
        self, text: str, account_email: str | None, *, related: bool = False
    ) -> SearchResults:
        """Only the current Gmail connection can supply the saved-mail scope."""
        identity = self._search_identity
        if (
            identity is None
            or identity.provider is not ProviderKind.GMAIL
            or identity.email_address != account_email
        ):
            account_email = None
        async with self._storage().session() as session:
            found = await SearchService(session).search(
                text,
                account_email=account_email,
                related=related,
                related_row_limit=10_000,
                provider_account_id=identity.provider_account_id if identity else None,
            )
        return found if identity is self._search_identity else SearchResults()

    async def current_search_hit(self, hit: SearchHit) -> bool:
        """Check the current scoped row before following a palette link or opening a brief."""
        identity = self._search_identity
        if (
            identity is None
            or identity.provider is not ProviderKind.GMAIL
            or identity.email_address != hit.account_email
            or identity.provider_account_id != hit.provider_account_id
        ):
            return False
        async with self._storage().session() as session:
            account = await search_account(
                session, identity.email_address, identity.provider_account_id
            )
            if account is None:
                return False
            if hit.kind is SearchKind.BRIEF and hit.day:
                brief = await DigestRepository(session).get_by_account_and_date(account.id, hit.day)
                return bool(
                    identity is self._search_identity
                    and brief
                    and brief.generated_at_utc == hit.when
                )
            if hit.kind is SearchKind.MAIL and hit.message_id:
                message = await MessageRepository(session).get_by_provider_message_id(
                    account.id, hit.message_id
                )
                return bool(
                    identity is self._search_identity
                    and message
                    and message.web_link == hit.web_link
                    and message.received_at_utc == hit.when
                    and message.is_in_inbox == hit.open
                    and (message.subject or "(no subject)") == hit.title
                    and (message.sender_name or message.sender_address) == hit.detail
                )
        return False

    async def inbox_position(self, account_email: str, provider_message_id: str) -> int | None:
        """Where a cached message is in the Inbox page's order, or None outside the Inbox."""
        async with self._storage().session() as session:
            account = await _gmail_account(session, account_email)
            if account is None:
                return None
            return await MessageRepository(session).inbox_position(account.id, provider_message_id)

    async def set_wanted(self, account_email: str, provider_message_id: str, wanted: bool) -> None:
        """Mark a cached message as one that should have been in a brief, or unmark it
        (ADR 0020). Local only: Gmail is never told."""
        async with self._storage().session() as session:
            account = await _gmail_account(session, account_email)
            if account is None:
                raise ValueError("Choose a message from the connected Gmail account.")
            changed = await MessageRepository(session).set_review_wanted(
                account.id, (provider_message_id,), datetime.now(UTC) if wanted else None
            )
            await session.commit()
            logger.info("Wanted mark %s on %d messages", "set" if wanted else "cleared", changed)

    async def cached_messages(self, account_id: int, day: date, offset: int = 0) -> CachedMailPage:
        try:
            zone = owner_zone(await self.get_owner_preferences())
        except PreferencesUnavailableError:
            zone = resolve_timezone(None)  # Browsing only displays local data.
        window = day_window(day, zone)
        async with self._storage().session() as session:
            account = await AccountRepository(session).get_by_id(account_id)
            if account is None or account.provider != ProviderKind.GMAIL.value:
                raise ValueError("Choose an existing cached Gmail account.")
            rows, more = await MessageRepository(session).get_cached_page(
                account_id,
                window.start_utc,
                window.end_utc,
                offset=offset,
            )
            return CachedMailPage(
                account=CachedAccount(
                    account_id=account.id,
                    email_address=account.email_address,
                    last_sync_at_utc=account.last_sync_at_utc,
                ),
                local_date=day,
                timezone_name=zone.key,
                offset=offset,
                has_more=more,
                messages=tuple(
                    MessageRepository.to_domain(
                        row,
                        account.provider_account_id,
                        ProviderKind.GMAIL,
                    )
                    for row in rows
                ),
            )

    async def save_preferences(self, preferences: DesktopPreferences) -> None:
        def save() -> None:
            if preferences.gmail_oauth_client_path is not None:
                DesktopClient.load(preferences.gmail_oauth_client_path)
            self._preferences.save(preferences)

        await asyncio.to_thread(save)

    async def save_key(self, key: SecretStr) -> None:
        def save() -> None:
            GroqKeyStore().save(key)

        await asyncio.to_thread(save)

    async def remove_key(self) -> None:
        def clear() -> None:
            GroqKeyStore().clear()

        await asyncio.to_thread(clear)

    async def revoke_consent(self) -> int:
        if self._database is None:
            raise RuntimeError("Desktop storage is not initialized.")
        async with self._database.transaction() as session:
            accounts = await AccountRepository(session).list_all()
            consents = ConsentRepository(session)
            count = 0
            now = datetime.now(UTC)
            for account in accounts:
                if account.provider == ProviderKind.GMAIL.value:
                    count += await consents.revoke_all(account.id, "groq", now)
                    count += await consents.revoke_all(account.id, "local", now)
            # AI drafting's consent belongs to the owner, not an account (ADR 0013).
            count += await OwnerConsentRepository(session).revoke_all("groq", now)
        await self._stop_local_model()
        return count

    def _storage(self) -> Database:
        if self._database is None:
            raise RuntimeError("Desktop storage is not initialized.")
        return self._database

    async def insights(self) -> InsightsBackend:
        return InsightsBackend(self._storage(), google_on=self._calendar_allowed is True)

    async def list_actions(self, view: ActionFilter) -> tuple[Action, ...]:
        async with self._storage().session() as session:
            return await ActionService(session).list_actions(view)

    async def task_evidence(self, public_id: str, account_email: str | None) -> TaskEvidence:
        identity = self._search_identity
        scope = identity if identity and identity.email_address == account_email else None
        review = bool(scope and (await self.get_preferences()).settings().reply_evidence)
        async with self._storage().session() as session:
            result = await task_evidence(session, public_id, scope, reply_evidence=review)
        if identity is not self._search_identity:
            async with self._storage().session() as session:
                return await task_evidence(session, public_id, None)
        return result

    async def get_action(self, public_id: str) -> Action:
        """Read one canonical task independently of view filters and list limits."""
        async with self._storage().session() as session:
            return await ActionService(session).get(public_id)

    async def capture(self, request: CaptureRequest) -> Action | Draft:
        """Owner capture uses a separate local session, including during email work."""
        async with self._storage().session() as session:
            if request.kind == "task":
                return await ActionService(session).create(
                    request.task_edit(),
                    command_id=request.command_id,
                    capture_pending=request.review,
                )
            return await DraftService(session).create_note(
                request.note_edit(), command_id=request.command_id, capture_pending=request.review
            )

    async def day_plans(self, first: date, last: date) -> tuple[DayPlan, ...]:
        """Each day's focus from ``first`` to ``last``, in date order: local data only."""
        async with self._storage().session() as session:
            return await DayPlanService(session).load_range(first, last)

    async def focus_candidates(self, day: date, text: str = "") -> tuple[Action, ...]:
        async with self._storage().session() as session:
            return await DayPlanService(session).candidates(text, day=day)

    async def capture_inbox(self) -> tuple[Action | Draft, ...]:
        async with self._storage().session() as session:
            return await CaptureService(session).inbox()

    async def keep_capture(self, record: Action | Draft) -> Action | Draft:
        async with self._storage().session() as session:
            return await CaptureService(session).keep(
                "task" if isinstance(record, Action) else "note", record.public_id, record.revision
            )

    async def preview_plan_transfer(
        self, source: date, destination: date, move: bool
    ) -> PlanTransfer:
        async with self._storage().session() as session:
            return await DayPlanService(session).preview_transfer(source, destination, move=move)

    async def apply_plan_transfer(self, preview: PlanTransfer, zone: ZoneInfo) -> DayPlan:
        async with self._storage().session() as session:
            return await DayPlanService(session).transfer(preview, zone)

    async def select_day_task(
        self, day: date, zone: ZoneInfo, task_id: str, revision: int
    ) -> DayPlan:
        async with self._storage().session() as session:
            return await DayPlanService(session).select(day, zone, task_id, revision)

    async def deselect_day_task(self, day: date, item_id: str, revision: int) -> DayPlan:
        async with self._storage().session() as session:
            return await DayPlanService(session).deselect(day, item_id, revision)

    async def reorder_day_tasks(
        self, day: date, item_ids: tuple[str, ...], revision: int
    ) -> DayPlan:
        async with self._storage().session() as session:
            return await DayPlanService(session).reorder(day, item_ids, revision)

    async def accept_suggestion(self, suggestion_id: int) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).accept(suggestion_id)

    async def brief_links(self, digest: DailyDigest) -> dict[str, tuple[ThreadLink, ...]]:
        """The live, open actions that continue each item's thread; local data only."""
        async with self._storage().session() as session:
            return await ActionService(session).thread_links(
                digest.account_id, (item.message_key for item in digest.items)
            )

    # Follow-up proposals (ADR 0016): derived after a brief, applied only when the owner asks.

    async def brief_proposals(self, digest: DailyDigest) -> dict[str, tuple[ActionProposal, ...]]:
        """The pending proposals of live, open actions made from each item's email, by message
        key; local data only."""
        async with self._storage().session() as session:
            return await ProposalService(session).pending_for_messages(
                digest.account_id, (item.message_key for item in digest.items)
            )

    async def apply_proposal(self, proposal_id: int, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ProposalService(session).apply(proposal_id, revision)

    async def undo_apply_proposal(self, proposal_id: int, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ProposalService(session).undo_apply(proposal_id, revision)

    async def dismiss_proposal(self, proposal_id: int) -> None:
        async with self._storage().session() as session:
            await ProposalService(session).dismiss(proposal_id)

    async def restore_proposal(self, proposal_id: int) -> None:
        async with self._storage().session() as session:
            await ProposalService(session).restore(proposal_id)

    async def accept_into(self, suggestion_id: int, public_id: str, revision: int) -> AcceptedInto:
        async with self._storage().session() as session:
            return await ActionService(session).accept_into(suggestion_id, public_id, revision)

    async def undo_accept_into(
        self,
        suggestion_id: int,
        public_id: str,
        revision: int,
        remove_source: bool,
        *,
        previous: DecisionSnapshot,
    ) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).undo_accept_into(
                suggestion_id, public_id, revision, remove_source, previous=previous
            )

    async def mark_thread_seen(self, public_id: str, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).mark_thread_seen(public_id, revision)

    async def dismiss_suggestion(self, suggestion_id: int) -> None:
        async with self._storage().session() as session:
            await ActionService(session).dismiss(suggestion_id)

    async def restore_suggestion(self, suggestion_id: int) -> None:
        async with self._storage().session() as session:
            await ActionService(session).restore_suggestion(suggestion_id)

    async def unaccept_action(self, public_id: str, revision: int) -> None:
        async with self._storage().session() as session:
            await ActionService(session).unaccept(public_id, revision)

    async def list_projects(self) -> tuple[Project, ...]:
        async with self._storage().session() as session:
            return await ProjectService(session).list_projects()

    async def list_areas(self) -> tuple[LifeArea, ...]:
        async with self._storage().session() as session:
            return await ProjectService(session).list_areas()

    async def list_organization(
        self,
    ) -> tuple[tuple[Project, ...], tuple[LifeArea, ...], tuple[str, ...], tuple[str, ...]]:
        """Projects, areas, and the tags and people in use, from one session, for each Actions
        refresh."""
        async with self._storage().session() as session:
            projects = ProjectService(session)
            actions = ActionService(session)
            return (
                await projects.list_projects(),
                await projects.list_areas(),
                await actions.list_tags(),
                await actions.list_people(),
            )

    async def save_organization(
        self, kind: str, public_id: str | None, revision: int | None, edit: AreaEdit
    ) -> Project | LifeArea:
        async with self._storage().session() as session:
            service = ProjectService(session)
            if kind == "project" and isinstance(edit, ProjectEdit):
                if public_id is None:
                    return await service.create_project(edit)
                if revision is not None:
                    return await service.save_project(public_id, revision, edit)
            elif kind == "area":
                if public_id is None:
                    return await service.create_area(edit)
                if revision is not None:
                    return await service.save_area(public_id, revision, edit)
            raise ValueError("Choose a project or life area and reload its current revision.")

    async def archive_project(self, public_id: str, revision: int, archived: bool) -> Project:
        async with self._storage().session() as session:
            return await ProjectService(session).archive_project(public_id, revision, archived)

    async def delete_area(self, public_id: str, revision: int) -> None:
        async with self._storage().session() as session:
            await ProjectService(session).delete_area(public_id, revision)

    async def list_grouped_actions(
        self, view: ActionFilter, group: str, group_id: str | None
    ) -> tuple[Action, ...]:
        async with self._storage().session() as session:
            return await ActionService(session).list_actions(view, group=group, group_id=group_id)

    async def count_grouped_actions(
        self, view: ActionFilter, group: str, group_id: str | None
    ) -> int:
        async with self._storage().session() as session:
            return await ActionService(session).count_actions(view, group=group, group_id=group_id)

    async def create_action(
        self,
        edit: ActionEdit,
        steps: Sequence[StepEdit],
        repeat: RepeatRule | None = None,
        deadline: DeadlineChange | None = None,
        *,
        command_id: str | None = None,
    ) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).create(
                edit, steps, repeat, deadline, command_id=command_id
            )

    async def undo_action_status(self, public_id: str, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).undo_status(public_id, revision)

    async def save_action(
        self,
        public_id: str,
        revision: int,
        edit: ActionEdit,
        steps: Sequence[StepEdit] | None = None,
        repeat: RepeatEdit | None = None,
        deadline: DeadlineChange | None = None,
    ) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).save(
                public_id, revision, edit, steps, repeat, deadline
            )

    async def set_step_done(
        self, public_id: str, revision: int, step_id: int, done: bool
    ) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).set_step_done(public_id, revision, step_id, done)

    async def add_step(self, public_id: str, revision: int, text: str) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).add_step(public_id, revision, text)

    async def complete_action(self, public_id: str, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).complete(public_id, revision)

    async def skip_action(self, public_id: str, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).skip(public_id, revision)

    async def reopen_action(self, public_id: str, revision: int) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).reopen(public_id, revision)

    async def delete_action(self, public_id: str, revision: int) -> None:
        async with self._storage().session() as session:
            await ActionService(session).delete(public_id, revision)

    async def restore_action(self, public_id: str) -> Action:
        async with self._storage().session() as session:
            return await ActionService(session).restore(public_id)

    async def count_actions(self, view: ActionFilter) -> int:
        async with self._storage().session() as session:
            return await ActionService(session).count_actions(view)

    # Drafts use local storage only: no call here reaches Gmail, Groq or the network.

    async def list_drafts(self) -> tuple[DraftSummary, ...]:
        async with self._storage().session() as session:
            return await DraftService(session).list_summaries()

    async def get_draft(self, public_id: str) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).get(public_id)

    async def create_draft(self, kind: DraftKind, project_public_id: str | None = None) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).create(kind, project_public_id=project_public_id)

    async def set_note_project(
        self, public_id: str, revision: int, project_public_id: str | None
    ) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).set_project(public_id, revision, project_public_id)

    async def set_note_task(
        self, public_id: str, revision: int, action_public_id: str | None
    ) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).set_task(public_id, revision, action_public_id)

    async def task_choices(self, text: str = "") -> tuple[TaskChoice, ...]:
        """Tasks a note can link to: live, open first, matching every word of ``text``."""
        async with self._storage().session() as session:
            return await ActionService(session).title_matches(text)

    async def create_reply_draft(self, account_email: str, provider_message_id: str) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).create_reply(account_email, provider_message_id)

    async def create_draft_for_action(self, public_id: str, kind: DraftKind) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).create_for_action(public_id, kind)

    async def autosave_draft(self, public_id: str, revision: int, edit: DraftEdit) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).autosave(public_id, revision, edit)

    async def checkpoint_draft(self, public_id: str, revision: int) -> DraftVersionInfo | None:
        async with self._storage().session() as session:
            return await DraftService(session).checkpoint(public_id, revision)

    async def draft_versions(self, public_id: str) -> tuple[DraftVersionInfo, ...]:
        async with self._storage().session() as session:
            return await DraftService(session).versions(public_id)

    async def draft_version(self, public_id: str, number: int) -> DraftVersion:
        async with self._storage().session() as session:
            return await DraftService(session).version(public_id, number)

    async def restore_draft_version(self, public_id: str, revision: int, number: int) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).restore_version(public_id, revision, number)

    async def save_draft_as_new(self, public_id: str, edit: DraftEdit) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).save_as_new(public_id, edit)

    async def delete_draft(self, public_id: str, revision: int) -> None:
        async with self._storage().session() as session:
            await DraftService(session).delete(public_id, revision)

    async def restore_draft(self, public_id: str) -> Draft:
        async with self._storage().session() as session:
            return await DraftService(session).restore(public_id)

    # AI drafting (ADR 0013). Groq and, only when the owner chooses the email, Gmail are
    # opened for each call and closed afterwards.

    @asynccontextmanager
    async def _drafting(self, *, email: bool) -> AsyncIterator[DraftingService]:
        """AI drafting over Groq, with the owner's zone and sender exclusions. With ``email``
        it can download the email being replied to, opening Gmail (silent sign-in only) for
        that download alone."""
        preferences = await self.get_owner_preferences()
        settings = await self._settings(preferences)
        bodies = (
            BodyService(
                GmailBodies(gmail_provider, settings, silent_only=True),
                limit=settings.ai_body_character_limit,
            )
            if email
            else None
        )
        async with groq_provider(settings) as ai, self._storage().session() as session:
            yield DraftingService(
                session,
                ai,
                bodies,
                zone=owner_zone(preferences),
                excluded_senders=preferences.excluded_senders,
            )

    async def available_drafting_parts(self, public_id: str) -> frozenset[DraftContextPart]:
        async with self._drafting(email=True) as service:
            return await service.available_parts(public_id)

    async def prepare_drafting(self, public_id: str, options: DraftingOptions) -> DraftingPlan:
        """Build what would be sent; choosing the email downloads its body now, in memory."""
        async with self._drafting(email=True) as service:
            return await service.prepare(public_id, options)

    async def generate_draft(
        self, plan: DraftingPlan, gate: DraftingGate, cancel: asyncio.Event
    ) -> DraftingOutcome:
        async with self._drafting(email=False) as service:
            return await service.generate(plan, gate, cancel)

    # The calendar (ADR 0018): local data only, so nothing here builds a provider.

    async def calendar_range(
        self, first_day: date, last_day: date, zone: ZoneInfo
    ) -> CalendarRange:
        async with self._storage().session() as session:
            return await EventService(session).list_range(
                first_day, last_day, zone, with_workload=True
            )

    async def today_summary(self, day: date, zone: ZoneInfo, now: datetime) -> DaySummary:
        """The Today page's "Your day": local data only, so it needs no Gmail or AI."""
        async with self._storage().session() as session:
            return await TodayService(session).summary(day, zone, now)

    # AI breakdown of one task (ADR 0033). Groq is opened only to prepare and run a
    # generation; applying, dismissing and undoing are local and need no key or model.

    async def prepare_breakdown(self, public_id: str, options: BreakdownOptions) -> BreakdownPlan:
        """Build exactly what would be sent, and its preview; nothing is sent or stored."""
        preferences = await self.get_owner_preferences()
        settings = await self._settings(preferences)
        async with groq_provider(settings) as ai, self._storage().session() as session:
            return await BreakdownService(
                session,
                ai,
                zone=owner_zone(preferences),
                local_mail=preferences.analysis_mode is AnalysisMode.LOCAL,
            ).prepare(public_id, options)

    async def run_breakdown(
        self, plan: BreakdownPlan, gate: BreakdownGate, cancel: asyncio.Event
    ) -> BreakdownOutcome:
        preferences = await self.get_owner_preferences()
        settings = await self._settings(preferences)
        async with groq_provider(settings) as ai, self._storage().session() as session:
            return await BreakdownService(session, ai).run(plan, gate, cancel)

    @asynccontextmanager
    async def _breakdowns(self) -> AsyncIterator[BreakdownService]:
        """The local side of AI breakdown: no provider, so nothing here can send, and no
        preferences, which recording, applying and undoing don't need."""
        async with self._storage().session() as session:
            yield BreakdownService(session)

    async def close_breakdown(
        self, plan: BreakdownPlan, ending: BreakdownEnding, error_code: str | None = None
    ) -> None:
        async with self._breakdowns() as service:
            await service.close(plan, ending, error_code)

    async def apply_breakdown(
        self, proposal: BreakdownProposal, kept: Sequence[KeptStep]
    ) -> BreakdownApplied:
        async with self._breakdowns() as service:
            return await service.apply(proposal, kept)

    async def dismiss_breakdown(self, generation_id: str) -> None:
        async with self._breakdowns() as service:
            await service.dismiss(generation_id)

    async def undo_breakdown(self, generation_id: str, revision: int) -> Action:
        async with self._breakdowns() as service:
            return await service.undo(generation_id, revision)

    async def owner_consents(self) -> tuple[str, ...]:
        """The owner's AI uses with active consent: drafting, calendar planning, breakdown."""
        async with self._storage().session() as session:
            return await active_owner_uses(session, "groq")

    # The weekly review (P5-1): local data only.

    def _weekly_review(self) -> WeeklyReviewService:
        return WeeklyReviewService(self._storage(), google_on=self._calendar_allowed is True)

    async def weekly_review(self, week: date, zone: ZoneInfo) -> WeeklyReview:
        return await self._weekly_review().load(week, zone)

    async def mark_week_reviewed(
        self, week: date, revision: int | None, reviewed: bool
    ) -> WeeklyReviewRecord:
        return await self._weekly_review().mark_reviewed(week, revision, reviewed=reviewed)

    async def attach_week_reflection(
        self, week: date, revision: int | None, note_public_id: str
    ) -> WeeklyReviewRecord:
        return await self._weekly_review().attach_reflection(week, revision, note_public_id)

    async def create_event(self, edit: EventEdit) -> CalendarEvent:
        async with self._storage().session() as session:
            return await EventService(session).create(edit)

    async def save_event(self, public_id: str, revision: int, edit: EventEdit) -> CalendarEvent:
        async with self._storage().session() as session:
            return await EventService(session).save(public_id, revision, edit)

    async def delete_event(self, public_id: str, revision: int) -> None:
        async with self._storage().session() as session:
            await EventService(session).delete(public_id, revision)

    async def restore_event(self, public_id: str) -> CalendarEvent:
        async with self._storage().session() as session:
            return await EventService(session).restore(public_id)

    # Work blocks (ADR 0028): local only, and never a change to the task.

    async def open_task_choices(self, text: str = "") -> tuple[TaskChoice, ...]:
        async with self._storage().session() as session:
            return await ActionService(session).title_matches(text, open_only=True)

    async def schedule_block(
        self, action_public_id: str, time: BlockTime, *, command_id: str | None = None
    ) -> BlockSaved:
        result = await self.block_command(
            command_id or str(uuid4()), "schedule", action_public_id, time=time
        )
        assert isinstance(result, BlockSaved)
        return result

    async def move_block(
        self, public_id: str, revision: int, time: BlockTime, *, command_id: str | None = None
    ) -> BlockSaved:
        result = await self.block_command(
            command_id or str(uuid4()), "move", public_id, revision=revision, time=time
        )
        assert isinstance(result, BlockSaved)
        return result

    async def undo_block_move(
        self, public_id: str, revision: int, previous: BlockTime, *, command_id: str | None = None
    ) -> BlockSaved:
        result = await self.block_command(
            command_id or str(uuid4()), "undo_move", public_id, revision=revision, time=previous
        )
        assert isinstance(result, BlockSaved)
        return result

    async def unschedule_block(
        self, public_id: str, revision: int, *, command_id: str | None = None
    ) -> WorkBlock:
        result = await self.block_command(
            command_id or str(uuid4()), "unschedule", public_id, revision=revision
        )
        assert isinstance(result, WorkBlock)
        return result

    async def restore_block(self, public_id: str, *, command_id: str | None = None) -> BlockSaved:
        result = await self.block_command(command_id or str(uuid4()), "restore", public_id)
        assert isinstance(result, BlockSaved)
        return result

    async def planning_candidates(
        self,
        first: date,
        last: date,
        *,
        query: str = "",
        offset: int = 0,
        needs_time: bool = True,
        project_id: str | None = None,
        focus_only: bool = False,
        focus_day: date | None = None,
    ) -> PlanningCandidatePage:
        async with self._storage().session() as session:
            return await SchedulingService(session).candidates(
                first,
                last,
                query=query,
                offset=offset,
                needs_time=needs_time,
                project_id=project_id,
                focus_only=focus_only,
                focus_day=focus_day,
            )

    async def review_schedule(self, request: SchedulingRequest) -> PlanningReview:
        async with self._storage().session() as session:
            return await SchedulingService(session).review(request)

    async def apply_schedule(
        self,
        proposal: SchedulingProposal,
        selected: tuple[str, ...],
        command_id: str,
        *,
        acknowledged_knowledge: str | None = None,
    ) -> PlanningResult:
        async with self._storage().session() as session:
            return await SchedulingService(session).apply(
                proposal, selected, command_id, acknowledged_knowledge=acknowledged_knowledge
            )

    async def undo_schedule(self, token: PlanningUndo, command_id: str) -> PlanningResult:
        async with self._storage().session() as session:
            return await SchedulingService(session).undo(token, command_id)

    async def block_command(
        self,
        command_id: str,
        operation: str,
        target: str,
        *,
        revision: int | None = None,
        time: BlockTime | None = None,
        locked: bool | None = None,
    ) -> BlockSaved | WorkBlock:
        async with self._storage().session() as session:
            return await WorkBlockService(session).command(
                command_id, operation, target, revision=revision, time=time, locked=locked
            )

    async def lock_block(self, public_id: str, revision: int, locked: bool) -> BlockSaved:
        async with self._storage().session() as session:
            return await WorkBlockService(session).set_locked(public_id, revision, locked)

    # Working hours and the tasks to schedule (ADR 0029): local only.

    async def working_hours(self) -> WorkingHours:
        async with self._storage().session() as session:
            return await AvailabilityService(session).hours()

    async def save_working_hours(self, edit: HoursEdit, revision: int) -> WorkingHours:
        async with self._storage().session() as session:
            return await AvailabilityService(session).save_hours(edit, revision)

    async def next_free(
        self, after: datetime, length_minutes: int, zone: ZoneInfo
    ) -> datetime | None:
        async with self._storage().session() as session:
            return await AvailabilityService(session).next_free(after, length_minutes, zone)

    async def unscheduled_tasks(self, today: date, zone: ZoneInfo) -> UnscheduledTasks:
        async with self._storage().session() as session:
            return await AvailabilityService(session).unscheduled(today, zone)

    # Plan with AI (ADR 0018, phase 3b): Groq is opened for each call and closed afterwards;
    # applying and undoing are local.

    async def prepare_planning(
        self, options: PlanningOptions, first_day: date, zone: ZoneInfo
    ) -> PreparedPlan:
        """Build exactly what would be sent, and its preview; nothing is sent."""
        settings = await self._settings(await self.get_owner_preferences())
        async with groq_provider(settings) as ai, self._storage().session() as session:
            return await CalendarPlanningService(session, ai).prepare(options, first_day, zone)

    async def generate_planning(
        self, plan: PreparedPlan, gate: PlanningGate, cancel: asyncio.Event
    ) -> PlanningOutcome:
        settings = await self._settings(await self.get_owner_preferences())
        async with groq_provider(settings) as ai, self._storage().session() as session:
            return await CalendarPlanningService(session, ai).generate(plan, gate, cancel)

    async def apply_calendar_changes(self, changes: Sequence[EventChange]) -> AppliedBatch:
        async with self._storage().session() as session:
            return await EventService(session).apply_changes(changes)

    async def undo_calendar_changes(self, batch: AppliedBatch) -> None:
        async with self._storage().session() as session:
            await EventService(session).undo_changes(batch)

    # Google Calendar, read-only, over the one Google sign-in (ADR 0019).

    async def _forget_legacy_calendar_sign_in(self) -> None:
        """Delete the separate calendar sign-in ADR 0019 replaced, once per start; a leftover
        entry is harmless, so a failure here never fails a sign-in."""
        if self._legacy_checked:
            return
        self._legacy_checked = True
        try:
            await asyncio.to_thread(forget_legacy_sign_in)
        except Exception as exc:
            logger.info("Old calendar sign-in not removed: %s", type(exc).__name__)

    async def calendar_allowed(self) -> bool | None:
        """Whether this start's Google sign-in allows Calendar: None before Gmail connects or
        after Disconnect. Nothing is sent."""
        return self._calendar_allowed

    async def allow_calendar(self) -> bool:
        """Ask Google in the browser to add the calendar permissions to the one sign-in."""
        settings = (await self.get_preferences()).settings()
        async with gmail_auth(settings) as auth:
            await auth.connect(ask_again=True)
            self._calendar_allowed = auth.calendar_allowed
        await self._forget_legacy_calendar_sign_in()
        return self._calendar_allowed

    async def sync_calendar(self, around: date, zone: ZoneInfo) -> CalendarSyncResult:
        settings = (await self.get_preferences()).settings()
        async with google_calendar(settings) as reader, self._storage().session() as session:
            try:
                await reader.auth.connect(silent_only=True)
            except AuthenticationRequiredError:
                await forget_cache(session)
                self._calendar_allowed = None
                raise
            self._calendar_allowed = reader.auth.calendar_allowed
            if not self._calendar_allowed:
                await forget_cache(session)  # Calendar access was taken away at Google.
                raise CalendarNotAllowedError(NOT_ALLOWED)
            return await CalendarSyncService(session, reader).sync(around, zone)

    async def close(self) -> None:
        await self._local_host.close()
        if self._database is not None:
            await self._database.dispose()
            self._database = None
