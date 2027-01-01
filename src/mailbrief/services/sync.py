"""Email synchronization service coordinating provider retrieval and database persistence."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any, Final

from mailbrief.domain.digests import SyncProgress, SyncResult, SyncStage, SyncStatus
from mailbrief.domain.messages import MessagePage
from mailbrief.domain.run_stats import observe
from mailbrief.ports.email_provider import EmailProvider
from mailbrief.ports.errors import (
    AuthenticationRequiredError,
    ProviderContinuationError,
    ProviderError,
    ProviderPermissionError,
    ProviderRateLimitError,
    ProviderResponseError,
)
from mailbrief.ports.inbox import InboxReader
from mailbrief.services.calendar import DayWindow
from mailbrief.storage.inbox_scan import InboxScanRepository
from mailbrief.storage.repositories import (
    AccountRepository,
    MessageRepository,
    SyncRunRepository,
)

logger = logging.getLogger(__name__)

MAX_RUN_WORK_SECONDS = 180.0
MAX_SINGLE_WAIT_SECONDS = 60.0
MAX_TOTAL_WAIT_SECONDS = 120.0
SYNC_RUN_TIMEOUT: Final = "SYNC_RUN_TIMEOUT"
METADATA_ITEMS_FAILED: Final = "METADATA_ITEMS_FAILED"
# Every code a sync can end with, besides a provider's own rate-limit code, which is passed
# on as it is. The desktop has guidance for each one (ui/diagnostics.py ERROR_MESSAGES).
SYNC_ERROR_CODES: Final = (
    "AUTH_REQUIRED",
    "PERMISSION_DENIED",
    "RATE_LIMITED",
    "PROVIDER_RESPONSE_ERROR",
    "PROVIDER_ERROR",
    "UNKNOWN_ERROR",
    SYNC_RUN_TIMEOUT,
    METADATA_ITEMS_FAILED,
)


def sanitize_error_code(exc: Exception) -> str:
    """Map exception types to closed, non-sensitive audit error codes."""
    if isinstance(exc, AuthenticationRequiredError):
        return "AUTH_REQUIRED"
    if isinstance(exc, ProviderPermissionError):
        return "PERMISSION_DENIED"
    if isinstance(exc, ProviderRateLimitError):
        return "RATE_LIMITED"
    if isinstance(exc, ProviderResponseError):
        return "PROVIDER_RESPONSE_ERROR"
    if isinstance(exc, ProviderError):
        return "PROVIDER_ERROR"
    return "UNKNOWN_ERROR"


async def _stopped_while_waiting(seconds: float, cancel: asyncio.Event | None) -> bool:
    """Wait out a provider's rate limit; True when ``cancel`` was set before it ended."""
    try:
        await asyncio.wait_for((cancel or asyncio.Event()).wait(), seconds)
    except TimeoutError:
        return False
    return True


class SyncService:
    """Coordinates email retrieval from EmailProvider and atomic SQLite storage."""

    def __init__(
        self,
        *,
        provider: EmailProvider,
        message_repo: MessageRepository,
        sync_run_repo: SyncRunRepository,
        account_repo: AccountRepository,
        session: Any = None,
    ) -> None:
        self._provider = provider
        self._message_repo = message_repo
        self._sync_run_repo = sync_run_repo
        self._account_repo = account_repo
        self._session = session or getattr(message_repo, "_session", None)

    async def _commit(self) -> None:
        if self._session:
            await self._session.commit()

    async def _rollback(self) -> None:
        if self._session:
            await self._session.rollback()

    async def sync_day(
        self,
        *,
        account_id: int,
        account_identity: str,
        window: DayWindow,
        progress: Callable[[SyncProgress], None] | None = None,
        cancel: asyncio.Event | None = None,
        record_last_sync: bool = True,
        gmail_account: str | None = None,
    ) -> SyncResult:
        """Fetch every page for the local-day window, committing each page as it arrives.

        Only a complete, error-free enumeration reconciles Inbox membership, as it is now,
        and, when ``record_last_sync`` is true (today's window), advances the account's
        last-sync time. Provider rate-limit waits of up to MAX_SINGLE_WAIT_SECONDS are honored by
        resuming from the last committed page; a cancel ends the wait at once.
        """

        def pages(continuation: str | None) -> AsyncIterator[MessagePage]:
            return self._provider.iter_message_pages(
                range_start_utc=window.start_utc,
                range_end_utc=window.end_utc,
                continuation=continuation,
            )

        return await self._sync_pages(
            account_id=account_id,
            account_identity=account_identity,
            window=window,
            pages=pages,
            progress=progress,
            cancel=cancel,
            record_last_sync=record_last_sync,
            gmail_account=gmail_account,
        )

    async def sync_inbox(
        self,
        *,
        reader: InboxReader,
        account_id: int,
        account_identity: str,
        progress: Callable[[SyncProgress], None] | None = None,
        cancel: asyncio.Event | None = None,
    ) -> SyncResult:
        """Sync all current Inbox metadata; reconcile only after complete enumeration.

        This does not advance the daily-brief watermark or download bodies. A scan may
        finish from a checkpoint, so what was cached after it began is left as it is.
        """
        now = datetime.now(UTC)
        window = DayWindow(
            now.date(), "UTC", datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)
        )
        return await self._sync_pages(
            account_id=account_id,
            account_identity=account_identity,
            window=window,
            pages=reader.iter_inbox_pages,
            progress=progress,
            cancel=cancel,
            record_last_sync=False,
            resume_inbox=True,
        )

    async def _sync_pages(
        self,
        *,
        account_id: int,
        account_identity: str,
        window: DayWindow,
        pages: Callable[[str | None], AsyncIterator[MessagePage]],
        progress: Callable[[SyncProgress], None] | None,
        cancel: asyncio.Event | None,
        record_last_sync: bool,
        resume_inbox: bool = False,
        gmail_account: str | None = None,
    ) -> SyncResult:
        scans = None
        if resume_inbox:
            assert self._session is not None
            scans = InboxScanRepository(self._session)
        saved = await scans.resume(account_id) if scans else None
        sync_run = (
            None
            if saved
            else await self._sync_run_repo.create_sync_run(
                account_id=account_id,
                range_start_utc=window.start_utc,
                range_end_utc=window.end_utc,
                status="started",
            )
        )
        await self._commit()
        if saved:
            sync_run_id, began = saved.run_id, saved.started_at_utc
        else:
            assert sync_run is not None
            sync_run_id, began = sync_run.id, sync_run.started_at_utc

        pages_count = saved.pages if saved else 0
        seen_ids: set[str] = set(saved.seen_ids) if saved else set()
        messages_count = len(seen_ids) if saved else 0
        failed_count = saved.failed if saved else 0
        local_wait_seconds = 0.0
        continuation: str | None = saved.continuation if saved else None
        committed = (pages_count, messages_count, failed_count, continuation)

        def emit_progress() -> None:
            if progress is None:
                return
            try:
                progress(
                    SyncProgress(
                        stage=SyncStage.FETCHING,
                        pages_fetched=pages_count,
                        messages_fetched=messages_count,
                        failed_message_count=failed_count,
                    )
                )
            except Exception as exc:
                logger.warning("Progress callback raised an exception: %s", type(exc).__name__)

        async def finish(status: SyncStatus, error_code: str | None) -> SyncResult:
            if scans and (status is SyncStatus.COMPLETE or continuation is None):
                await scans.discard(sync_run_id)
            await self._sync_run_repo.update_sync_run(
                sync_run_id,
                status=status,
                page_count=pages_count,
                message_count=messages_count,
                failed_message_count=failed_count,
                error_code=error_code,
                completed=True,
            )
            await self._commit()
            return SyncResult(
                account_id=account_identity,
                range_start_utc=window.start_utc,
                range_end_utc=window.end_utc,
                status=status,
                page_count=pages_count,
                message_count=messages_count,
                failed_message_count=failed_count,
                error_code=error_code,
            )

        work_start = time.monotonic()

        def work_budget_exceeded() -> bool:
            return (time.monotonic() - work_start) - local_wait_seconds > MAX_RUN_WORK_SECONDS

        emit_progress()
        try:
            while True:
                if work_budget_exceeded():
                    logger.warning("Sync run exceeded its active-work budget before a page")
                    status = SyncStatus.PARTIAL if pages_count > 0 else SyncStatus.FAILED
                    return await finish(status, SYNC_RUN_TIMEOUT)

                try:
                    async for page in pages(continuation):
                        if cancel is not None and cancel.is_set():
                            return await finish(SyncStatus.CANCELLED, None)

                        if gmail_account is not None and any(
                            m.provider.value != "gmail" or m.provider_account_id != gmail_account
                            for m in page.messages
                        ):
                            raise ProviderResponseError("Gmail returned a different account.")
                        if page.discarded_ids:
                            owner = await self._account_repo.get_by_id(account_id)
                            if (
                                owner is None
                                or owner.provider_account_id != page.discarded_account_id
                            ):
                                raise ProviderResponseError("Unconfirmed discard account.")
                            await self._message_repo.confirm_discard(account_id, page.discarded_ids)
                        await self._message_repo.upsert_messages(account_id, page.messages)
                        pages_count += 1
                        messages_count += len(page.messages)
                        failed_count += page.failed_message_count
                        seen_ids.update(
                            m.provider_message_id for m in page.messages if m.is_in_inbox
                        )
                        continuation = page.continuation
                        if scans:
                            messages_count = len(seen_ids)
                            await scans.remember(
                                sync_run_id,
                                account_id,
                                {m.provider_message_id for m in page.messages if m.is_in_inbox},
                                continuation,
                            )

                        await self._sync_run_repo.update_sync_run(
                            sync_run_id,
                            page_count=pages_count,
                            message_count=messages_count,
                            failed_message_count=failed_count,
                        )
                        await self._commit()
                        observe(account_id, page.messages)
                        committed = (pages_count, messages_count, failed_count, continuation)
                        emit_progress()

                        if continuation is not None and work_budget_exceeded():
                            logger.warning("Sync run exceeded its active-work budget")
                            return await finish(SyncStatus.PARTIAL, SYNC_RUN_TIMEOUT)
                    break

                except ProviderRateLimitError as exc:
                    total_wait_seconds = local_wait_seconds
                    wait_delay = exc.retry_after_seconds
                    if (
                        wait_delay is None
                        or wait_delay > MAX_SINGLE_WAIT_SECONDS
                        or (total_wait_seconds + wait_delay) > MAX_TOTAL_WAIT_SECONDS
                    ):
                        error_code = exc.provider_error_code or "RATE_LIMITED"
                        logger.warning(
                            "Rate-limit wait ceiling exceeded (wait=%s, waited=%.1fs): %s",
                            wait_delay,
                            total_wait_seconds,
                            error_code,
                        )
                        status = SyncStatus.PARTIAL if pages_count > 0 else SyncStatus.FAILED
                        return await finish(status, error_code)

                    logger.info("Honoring provider rate-limit wait of %.1fs", wait_delay)
                    emit_progress()
                    if await _stopped_while_waiting(wait_delay, cancel):
                        return await finish(SyncStatus.CANCELLED, None)
                    local_wait_seconds += wait_delay
                    # The loop resumes from `continuation`, the last committed page.

        except asyncio.CancelledError:
            await self._rollback()
            pages_count, messages_count, failed_count, continuation = committed
            await finish(SyncStatus.CANCELLED, None)
            raise

        except Exception as exc:
            await self._rollback()
            pages_count, messages_count, failed_count, continuation = committed
            if scans and isinstance(exc, ProviderContinuationError):
                continuation = None
            error_code = sanitize_error_code(exc)
            logger.error("Synchronization failed for account %s: %s", account_id, error_code)
            status = SyncStatus.PARTIAL if pages_count > 0 else SyncStatus.FAILED
            return await finish(status, error_code)

        if cancel is not None and cancel.is_set():
            return await finish(SyncStatus.CANCELLED, None)
        if failed_count:
            return await finish(SyncStatus.PARTIAL, METADATA_ITEMS_FAILED)

        await self._message_repo.reconcile_inbox(
            account_id,
            window.start_utc,
            window.end_utc,
            seen_ids,
            began_utc=began if scans else None,
        )
        if record_last_sync:
            await self._account_repo.update_last_sync(account_id, datetime.now(UTC))
        return await finish(SyncStatus.COMPLETE, None)
