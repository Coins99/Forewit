"""Search the owner's local records for the command palette (Ctrl+K).

Only this computer's SQLite is read: actions (title, notes, steps and who they wait on or
are for), drafts and notes (title and body), the owner's events (title and notes), cached
Google event titles, and the cached metadata of the connected Gmail account (subject, sender
and Gmail's preview snippet; bodies are never stored, so never searched). Nothing is sent
anywhere or written.
The query is the owner's text: logs carry only counts.

Ordinary search matches every word. An explicit request for related saved mail appends
partial matches after exact ones, using the same projection and account scope.
Queries are parameterized LIKE patterns with
the wildcards escaped, bounded to HITS_PER_KIND hits per kind (plus one, to know there are
more), so the work stays small without a full-text index.
"""

import logging
import string
from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute

from mailbrief.domain.actions import ActionStatus
from mailbrief.domain.drafts import DraftKind, first_line
from mailbrief.domain.messages import ProviderKind
from mailbrief.domain.search import (
    HITS_PER_KIND,
    SearchHit,
    SearchKind,
    SearchResults,
    query_terms,
)
from mailbrief.storage.repositories import AccountRepository
from mailbrief.storage.tables import (
    AccountTable,
    ActionStepTable,
    ActionTable,
    AnalysisTable,
    CalendarEventTable,
    DigestItemTable,
    DigestTable,
    DraftTable,
    GoogleCalendarTable,
    GoogleEventTable,
    MessageTable,
    ProjectTable,
)

logger = logging.getLogger(__name__)

_ESCAPE: Final = "\\"
# A text column of a mapped table.
_Text = QueryableAttribute[Any]


def like_pattern(term: str) -> str:
    """``term`` anywhere, with LIKE's wildcards and the escape character taken literally."""
    escaped = term.replace(_ESCAPE, _ESCAPE * 2).replace("%", r"\%").replace("_", r"\_")
    return f"%{escaped}%"


def _contains(column: _Text, term: str) -> ColumnElement[bool]:
    return column.ilike(like_pattern(term), escape=_ESCAPE)


def _every_term(terms: Sequence[str], columns: Sequence[_Text]) -> ColumnElement[bool]:
    """Each term in at least one of the columns."""
    return and_(*(or_(*(_contains(column, term) for column in columns)) for term in terms))


_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_BRIEF_COLUMNS: Final = (
    AnalysisTable.summary,
    AnalysisTable.action_text,
    MessageTable.subject,
    MessageTable.sender_address,
    MessageTable.body_preview,
)
_MAIL_COLUMNS: Final = (
    MessageTable.subject,
    MessageTable.sender_name,
    MessageTable.sender_address,
    MessageTable.body_preview,
)


async def search_account(
    session: AsyncSession,
    email: str,
    provider_account_id: str | None = None,
) -> AccountTable | None:
    """Gmail currently uses the address as identity. Never merge ambiguous cache rows."""
    account = await AccountRepository(session).get_by_provider_identity(
        ProviderKind.GMAIL, provider_account_id or email
    )
    if account is None or account.email_address != email:
        return None
    other = await session.scalar(
        select(AccountTable.id)
        .where(
            AccountTable.provider == ProviderKind.GMAIL.value,
            AccountTable.email_address == email,
            AccountTable.id != account.id,
        )
        .limit(1)
    )
    return account if other is None else None


def _excerpt(fields: Sequence[str | None], terms: Sequence[str]) -> tuple[int, str]:
    """Count distinct terms across the item. Show its best field near the first match."""
    seen: set[str] = set()
    best, offset, excerpt = 0, 0, ""
    for value in fields:
        if not value:
            continue
        text = " ".join(value.split())
        # SQLite LIKE is insensitive only to ASCII case. Avoid Unicode casefold here.
        folded = text.translate(_ASCII_LOWER)
        found = {term: pos for term in terms if (pos := folded.find(term)) >= 0}
        seen.update(found)
        if len(found) > best:
            best, excerpt, offset = len(found), text, min(found.values())
    if not seen:
        return 0, "Saved mail metadata"
    prefix = "Across multiple messages: " if len(seen) < len(terms) else ""
    if len(excerpt) + len(prefix) > 240 and offset > 30:
        excerpt = "\u2026" + excerpt[offset - 30 :]
    return len(seen), (prefix + excerpt)[:240]


def _term_count(terms: Sequence[str], columns: Sequence[_Text]) -> ColumnElement[int]:
    """One point per word, regardless of how many columns matched it."""
    scores = [
        case((or_(*(col.like(like_pattern(term), escape=_ESCAPE) for col in columns)), 1), else_=0)
        for term in terms
    ]
    return sum(scores[1:], scores[0])


class SearchService:
    """Read-only local search with one extra bounded projection for brief excerpts."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def search(
        self,
        text: str,
        *,
        account_email: str | None = None,
        provider_account_id: str | None = None,
        related: bool = False,
        related_row_limit: int | None = None,
        limit: int = HITS_PER_KIND,
        mail_only: bool = False,
    ) -> SearchResults:
        """What matches ``text`` (see query_terms): at most ``limit`` hits of each kind, in
        SearchKind's order. Mail is searched only for ``account_email``'s cached Gmail
        metadata, and not at all without it."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        terms = query_terms(text)
        if not terms:
            return SearchResults()
        account = (
            await search_account(self._session, account_email, provider_account_id)
            if account_email
            else None
        )
        # A bounded index probe avoids a full COUNT. Keep the ordinary search and
        # excerpt path when a mailbox exceeds the measured interactive range.
        available = True
        if related_row_limit is not None and len(terms) > 1:
            available = (
                account is not None
                and await self._session.scalar(
                    select(MessageTable.id)
                    .where(MessageTable.account_id == account.id)
                    .offset(related_row_limit)
                    .limit(1)
                )
                is None
            )
        related = related and available
        mail = await self._mail(terms, account, limit + 1, related=related) if account else []
        if mail_only:
            return SearchResults(
                hits=tuple(mail[:limit]),
                more=frozenset({SearchKind.MAIL}) if len(mail) > limit else frozenset(),
                related_available=available,
            )
        hits: list[SearchHit] = []
        more: set[SearchKind] = set()
        found = {
            SearchKind.ACTION: await self._actions(terms, limit + 1),
            SearchKind.WRITING: await self._writing(terms, limit + 1),
            SearchKind.EVENT: await self._events(terms, limit + 1),
            SearchKind.GOOGLE_EVENT: await self._google(terms, limit + 1),
            SearchKind.MAIL: mail,
            SearchKind.PROJECT: await self._projects(terms, limit + 1),
            SearchKind.BRIEF: await self._briefs(terms, account, limit + 1) if account else [],
        }
        for kind, kind_hits in found.items():
            if len(kind_hits) > limit:
                more.add(kind)
            hits.extend(kind_hits[:limit])
        logger.info("Search of %d words found %d records", len(terms), len(hits))
        return SearchResults(hits=tuple(hits), more=frozenset(more), related_available=available)

    async def _projects(self, terms: Sequence[str], limit: int) -> list[SearchHit]:
        rows = await self._session.scalars(
            select(ProjectTable)
            .where(_every_term(terms, (ProjectTable.name, ProjectTable.notes)))
            .order_by(ProjectTable.updated_at_utc.desc(), ProjectTable.public_id)
            .limit(limit)
        )
        return [
            SearchHit(
                kind=SearchKind.PROJECT,
                title=row.name,
                public_id=row.public_id,
                detail="Archived project" if row.archived_at_utc else "Project",
                when=row.updated_at_utc,
            )
            for row in rows
        ]

    async def _briefs(
        self, terms: Sequence[str], account: AccountTable, limit: int
    ) -> list[SearchHit]:
        # Every term must match the brief. They may occur in different items.
        items = (
            select(DigestItemTable.digest_id)
            .join(MessageTable, DigestItemTable.message_id == MessageTable.id)
            .outerjoin(
                AnalysisTable,
                and_(
                    DigestItemTable.analysis_id == AnalysisTable.id,
                    AnalysisTable.message_id == MessageTable.id,
                ),
            )
            .where(MessageTable.account_id == account.id)
        )
        matches = and_(
            *(
                items.where(
                    DigestItemTable.digest_id == DigestTable.id,
                    or_(*(_contains(column, term) for column in _BRIEF_COLUMNS)),
                ).exists()
                for term in terms
            )
        )
        rows = (
            await self._session.scalars(
                select(DigestTable)
                .where(DigestTable.account_id == account.id, matches)
                .order_by(DigestTable.local_date.desc(), DigestTable.id.desc())
                .limit(limit)
            )
        ).all()
        if not rows:
            return []
        # Only items of the bounded result set. First position wins score ties.
        candidates = await self._session.execute(
            items.add_columns(*_BRIEF_COLUMNS)
            .where(DigestItemTable.digest_id.in_([row.id for row in rows]))
            .order_by(DigestItemTable.digest_id, DigestItemTable.position)
        )
        folded = tuple(term.translate(_ASCII_LOWER) for term in terms)
        excerpts: dict[int, tuple[int, str]] = {}
        for candidate in candidates:
            key = candidate[0]
            score, detail = _excerpt(candidate[1:], folded)
            if key not in excerpts or score > excerpts[key][0]:
                excerpts[key] = (score, detail)
        return [
            SearchHit(
                kind=SearchKind.BRIEF,
                title=f"Saved brief \u00b7 {row.local_date.isoformat()}",
                day=row.local_date,
                account_email=account.email_address,
                provider_account_id=account.provider_account_id,
                when=row.generated_at_utc,
                detail=excerpts.get(row.id, (0, "Saved mail metadata"))[1],
            )
            for row in rows
        ]

    async def _actions(self, terms: Sequence[str], limit: int) -> list[SearchHit]:
        """Live actions, open ones first, then the most recently changed. A skipped occurrence
        of a repeating task is in no Actions view, so it isn't found either."""
        in_steps = [
            ActionTable.id.in_(
                select(ActionStepTable.action_id).where(_contains(ActionStepTable.text, term))
            )
            for term in terms
        ]
        matches = and_(
            *(
                or_(
                    _contains(ActionTable.title, term),
                    _contains(ActionTable.notes, term),
                    _contains(ActionTable.person, term),
                    step,
                )
                for term, step in zip(terms, in_steps, strict=True)
            )
        )
        rows = await self._session.scalars(
            select(ActionTable)
            .where(
                ActionTable.deleted_at_utc.is_(None),
                ActionTable.status != ActionStatus.SKIPPED.value,
                matches,
            )
            .order_by(
                case((ActionTable.status == "open", 0), else_=1),
                ActionTable.updated_at_utc.desc(),
                ActionTable.id.desc(),
            )
            .limit(limit)
        )
        return [
            SearchHit(
                kind=SearchKind.ACTION,
                title=row.title,
                public_id=row.public_id,
                when=row.updated_at_utc,
                open=row.status == "open",
                waiting=row.ownership == "waiting_for",
            )
            for row in rows
        ]

    async def _writing(self, terms: Sequence[str], limit: int) -> list[SearchHit]:
        """Live drafts and notes, the most recently changed first."""
        rows = await self._session.scalars(
            select(DraftTable)
            .where(
                DraftTable.deleted_at_utc.is_(None),
                _every_term(terms, (DraftTable.title, DraftTable.body)),
            )
            .order_by(DraftTable.updated_at_utc.desc(), DraftTable.id.desc())
            .limit(limit)
        )
        return [
            SearchHit(
                kind=SearchKind.WRITING,
                title=row.title.strip() or first_line(row.body) or f"Untitled {row.kind}",
                public_id=row.public_id,
                when=row.updated_at_utc,
                draft_kind=DraftKind(row.kind),
            )
            for row in rows
        ]

    async def _events(self, terms: Sequence[str], limit: int) -> list[SearchHit]:
        """The owner's live events, the latest first."""
        rows = await self._session.scalars(
            select(CalendarEventTable)
            .where(
                CalendarEventTable.deleted_at_utc.is_(None),
                _every_term(terms, (CalendarEventTable.title, CalendarEventTable.notes)),
            )
            .order_by(
                func.coalesce(
                    CalendarEventTable.starts_at_utc, CalendarEventTable.start_date
                ).desc(),
                CalendarEventTable.id.desc(),
            )
            .limit(limit)
        )
        return [
            SearchHit(
                kind=SearchKind.EVENT,
                title=row.title,
                public_id=row.public_id,
                when=row.starts_at_utc,
                day=row.start_date,
            )
            for row in rows
        ]

    async def _google(self, terms: Sequence[str], limit: int) -> list[SearchHit]:
        """Cached Google events, by title, the latest first."""
        rows = await self._session.execute(
            select(GoogleEventTable, GoogleCalendarTable.calendar_id, GoogleCalendarTable.name)
            .join(GoogleCalendarTable, GoogleCalendarTable.id == GoogleEventTable.calendar_row_id)
            .where(_every_term(terms, (GoogleEventTable.title,)))
            .order_by(
                func.coalesce(GoogleEventTable.starts_at_utc, GoogleEventTable.start_date).desc(),
                GoogleEventTable.id.desc(),
            )
            .limit(limit)
        )
        return [
            SearchHit(
                kind=SearchKind.GOOGLE_EVENT,
                title=event.title,
                detail=name,
                calendar_id=calendar_id,
                event_id=event.event_id,
                web_link=event.web_link,
                when=event.starts_at_utc,
                day=event.start_date,
            )
            for event, calendar_id, name in rows
        ]

    async def _mail(
        self,
        terms: Sequence[str],
        account: AccountTable,
        limit: int,
        *,
        related: bool,
    ) -> list[SearchHit]:
        """The current account's metadata, exact hits first in their original order."""
        newest = (MessageTable.received_at_utc.desc(), MessageTable.id.desc())
        scope = MessageTable.account_id == account.id
        if related and len(terms) > 1:
            # Score each scoped row once. Only partials get the subject/name tie-break.
            ranked = (
                select(
                    MessageTable.id,
                    _term_count(terms, _MAIL_COLUMNS).label("total"),
                    _term_count(terms, _MAIL_COLUMNS[:2]).label("strong"),
                )
                .where(scope)
                .cte("ranked")
                .prefix_with("MATERIALIZED")
            )
            boost = case((ranked.c.total < len(terms), ranked.c.strong), else_=0)
            query = (
                select(MessageTable)
                .join(ranked, ranked.c.id == MessageTable.id)
                .where(ranked.c.total > 0)
                .order_by(ranked.c.total.desc(), boost.desc(), *newest)
            )
        else:
            query = (
                select(MessageTable)
                .where(scope, _every_term(terms, _MAIL_COLUMNS))
                .order_by(*newest)
            )
        rows = await self._session.scalars(query.limit(limit))
        return [
            SearchHit(
                kind=SearchKind.MAIL,
                title=row.subject or "(no subject)",
                detail=row.sender_name or row.sender_address,
                message_id=row.provider_message_id,
                account_email=account.email_address,
                provider_account_id=account.provider_account_id,
                web_link=row.web_link,
                when=row.received_at_utc,
                open=row.is_in_inbox,
            )
            for row in rows
        ]
