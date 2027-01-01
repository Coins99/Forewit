"""Assemble deterministic daily briefs from analyzed messages and save them with coverage."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import (
    AnalysisCategory,
    DeadlinePrecision,
    MessageAnalysis,
    deadline_due_at,
)
from mailbrief.domain.briefs import AnalysisOutcome
from mailbrief.domain.digests import (
    DailyDigest,
    DigestCoverage,
    DigestItem,
    DigestSection,
    DigestStatus,
)
from mailbrief.domain.messages import RankedMessage
from mailbrief.infra.tasks import OperationStopped
from mailbrief.services.analysis import PlannedMessage
from mailbrief.services.calendar import DayWindow
from mailbrief.storage.actions import suggestion_views
from mailbrief.storage.proposal_jobs import ProposalJobs
from mailbrief.storage.proposals import ProposalBasis
from mailbrief.storage.repositories import DigestRepository

SECTION_ORDER = (
    DigestSection.ACTIONS,
    DigestSection.DEADLINES,
    DigestSection.DECISIONS,
    DigestSection.HIGHLIGHTS,
    DigestSection.FOLLOW_UPS,
)
# The outcomes whose messages a saved brief holds; any other outcome leaves its message out.
IN_BRIEF = (AnalysisOutcome.ANALYZED, AnalysisOutcome.REUSED)


def section_for(analysis: MessageAnalysis) -> DigestSection:
    """The one section an analyzed message belongs to."""
    if analysis.action_required:
        return DigestSection.ACTIONS
    if analysis.deadline_precision is not DeadlinePrecision.NONE:
        return DigestSection.DEADLINES
    if analysis.category is AnalysisCategory.DECISION:
        return DigestSection.DECISIONS
    return DigestSection.HIGHLIGHTS


def _due_at(analysis: MessageAnalysis) -> datetime | None:
    """When a dated deadline falls due: its instant, or the end of its local day."""
    return deadline_due_at(
        analysis.deadline_precision,
        analysis.deadline_date,
        analysis.deadline_at_utc,
        analysis.deadline_timezone,
    )


@dataclass(frozen=True, slots=True)
class _Entry:
    ranked: RankedMessage
    analysis: MessageAnalysis
    message_row_id: int
    analysis_row_id: int


def _entry(item: PlannedMessage) -> _Entry:
    if item.analysis is None or item.message_row_id is None or item.analysis_row_id is None:
        raise ValueError("an analyzed or reused message needs its analysis and row IDs")
    return _Entry(item.ranked, item.analysis, item.message_row_id, item.analysis_row_id)


def _section(entry: _Entry, outside_ids: frozenset[str]) -> DigestSection:
    """Replies from outside today's Inbox go to FOLLOW_UPS, whatever their category."""
    if entry.ranked.message.provider_message_id in outside_ids:
        return DigestSection.FOLLOW_UPS
    return section_for(entry.analysis)


def _order(entry: _Entry, outside_ids: frozenset[str]) -> tuple[int, int, float, int, float, str]:
    """Section, then dated deadlines by due instant, then rank, recency and ID."""
    due = _due_at(entry.analysis)
    message = entry.ranked.message
    return (
        SECTION_ORDER.index(_section(entry, outside_ids)),
        0 if due is not None else 1,
        due.timestamp() if due is not None else 0.0,
        -entry.ranked.score,
        -message.received_at_utc.timestamp(),
        message.provider_message_id,
    )


class DigestService:
    """Save one local day's brief from the analyzed shortlist."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._digests = DigestRepository(session)

    async def preview(
        self,
        *,
        account_email: str,
        window: DayWindow,
        generated_at: datetime,
        messages: Sequence[PlannedMessage],
        outside_ids: frozenset[str] = frozenset(),
    ) -> DailyDigest | None:
        """Project committed analyses without saving or replacing a canonical brief."""
        entries = sorted(
            (_entry(item) for item in messages if item.outcome in IN_BRIEF),
            key=lambda entry: _order(entry, outside_ids),
        )
        if not entries:
            return None
        views = await suggestion_views(
            self._session, [(entry.message_row_id, entry.analysis_row_id) for entry in entries]
        )
        items = []
        for position, entry in enumerate(entries):
            message, analysis = entry.ranked.message, entry.analysis
            items.append(
                DigestItem(
                    message_key=message.provider_message_id,
                    section=_section(entry, outside_ids),
                    position=position,
                    subject=message.subject,
                    sender=message.sender,
                    summary=analysis.summary,
                    clarify_target=analysis.review_reason == "ambiguous",
                    action_text=analysis.action_text,
                    deadline_text=analysis.deadline_text,
                    deadline_precision=analysis.deadline_precision,
                    deadline_date=analysis.deadline_date,
                    deadline_at_utc=analysis.deadline_at_utc,
                    evidence=analysis.evidence,
                    source_url=message.web_link,
                    suggestions=views.get(entry.message_row_id, ()),
                )
            )
        return DailyDigest(
            account_id=account_email,
            local_date=window.local_date,
            timezone_name=window.timezone_name,
            generated_at_utc=generated_at,
            status=DigestStatus.PARTIAL,
            items=tuple(items),
        )

    async def carried(
        self, account_id: int, local_date: date
    ) -> tuple[tuple[str, ...], frozenset[str]]:
        """The provider message IDs in that day's saved brief, in brief order, and which of
        them are replies from outside today's Inbox; a later run that day carries them
        forward."""
        return await self._digests.message_ids_for_date(account_id, local_date)

    async def save(
        self,
        *,
        account_id: int,
        account_email: str,
        window: DayWindow,
        messages: Sequence[PlannedMessage],
        coverage: DigestCoverage,
        basis: ProposalBasis | None = None,
        allowed: Callable[[], Awaitable[bool]] | None = None,
        outside_ids: frozenset[str] = frozenset(),
    ) -> DailyDigest | None:
        """Save and return the day's brief.

        The items of ``outside_ids`` (replies in tracked threads that weren't in today's
        Inbox) go to the FOLLOW_UPS section, last, whatever their category.

        Returns None without writing when nothing was usable and something failed, so
        the last good brief for the day stays in place.
        """
        entries = sorted(
            (_entry(item) for item in messages if item.outcome in IN_BRIEF),
            key=lambda entry: _order(entry, outside_ids),
        )
        if entries:
            complete = coverage.failed == 0 and coverage.sync_complete
            status = DigestStatus.COMPLETE if complete else DigestStatus.PARTIAL
        elif coverage.failed == 0 and coverage.sync_complete:
            status = DigestStatus.EMPTY
        else:
            return None
        items = [
            (entry.message_row_id, entry.analysis_row_id, position, _section(entry, outside_ids))
            for position, entry in enumerate(entries)
        ]
        try:
            saved = await self._digests.save_digest(
                account_id=account_id,
                local_date=window.local_date,
                timezone_name=window.timezone_name,
                status=status,
                items=items,
                coverage=coverage,
            )
            if basis is not None and entries:
                await ProposalJobs(self._session).enqueue(
                    saved, basis, {entry.analysis_row_id: entry.analysis for entry in entries}
                )
            if allowed is not None and not await allowed():
                raise OperationStopped
            await self._session.commit()
        except BaseException:
            await self._session.rollback()
            raise
        return await self._digests.load_domain(saved, account_email)
