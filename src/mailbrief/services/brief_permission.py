"""A short-lived capability for exactly one brief. Never persisted or logged."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from mailbrief.domain.analysis import AnalysisRequest
from mailbrief.domain.preferences import OwnerPreferences, sender_excluded
from mailbrief.ports.email_provider import EmailProvider
from mailbrief.services.preferences import PreferencesService
from mailbrief.storage.repositories import ConsentRepository
from mailbrief.storage.tables import AccountTable, AIConsentTable

# A change can commit while a permission reader closes or the mail account
# is awaited. Count ORM commits synchronously, including bulk consent updates.
_commit_revision = 0


@event.listens_for(Session, "after_commit")
def _committed(_session: Session) -> None:
    global _commit_revision
    _commit_revision += 1


@dataclass(frozen=True)
class Authority:
    epoch: int
    active: bool
    limit: int


async def authority(
    session: AsyncSession, account_id: int, provider: str, version: str
) -> Authority:
    row = (
        await session.execute(
            select(
                AIConsentTable.grant_epoch,
                AIConsentTable.revoked_at_utc,
                AIConsentTable.auto_send_limit,
            ).where(
                AIConsentTable.account_id == account_id,
                AIConsentTable.provider == provider,
                AIConsentTable.disclosure_version == version,
            )
        )
    ).one_or_none()
    if row is None:
        return Authority(0, False, 0)
    return Authority(row[0], row[1] is None, row[2] if row[1] is None else 0)


@dataclass(slots=True, repr=False)
class BriefPermission:
    session: AsyncSession
    mail: EmailProvider
    account_id: int
    identity: tuple[str, str]
    provider: str
    disclosure: str
    preferences: OwnerPreferences
    grant: Authority
    cancel: asyncio.Event | None
    _payload: tuple[AnalysisRequest, ...] = field(default=(), init=False)
    _stopped: bool = False
    first_grant: tuple[int, int] | None = None

    @classmethod
    async def capture(
        cls,
        session: AsyncSession,
        mail: EmailProvider,
        account: AccountTable,
        provider: str,
        disclosure: str,
        preferences: OwnerPreferences,
        cancel: asyncio.Event | None,
    ) -> Self:
        return cls(
            session,
            mail,
            account.id,
            (account.provider, account.provider_account_id),
            provider,
            disclosure,
            preferences,
            await authority(session, account.id, provider, disclosure),
            cancel,
        )

    def bind(self, requests: tuple[AnalysisRequest, ...], limit: int) -> None:
        if (
            len(requests) > limit
            or len({r.message_key for r in requests}) != len(requests)
            or any(
                sender_excluded(r.sender.address, self.preferences.excluded_senders)
                for r in requests
            )
        ):
            self._stopped = True
        self._payload = tuple(r.model_copy(deep=True) for r in requests)

    def accepts(self, requests: tuple[AnalysisRequest, ...]) -> bool:
        return (
            not self._stopped
            and self.grant.active
            and len({r.message_key for r in requests}) == len(requests)
            and all(r in self._payload for r in requests)
        )

    async def activate(self, now: datetime) -> bool:
        """Protect the interval between accepting a first preview and writing its grant."""
        if self.grant.active or not await self.allowed():
            return False
        try:
            grant = await ConsentRepository(self.session).grant(
                self.account_id, self.provider, self.disclosure, now
            )
            # The writer lock is now held. An independent reader sees the preceding
            # committed epoch, including any change that happened during the preview.
            if grant.grant_epoch != self.grant.epoch + 1 or not await self.allowed():
                await self.session.rollback()
                return False
            epoch = Authority(grant.grant_epoch, True, grant.auto_send_limit)
            key = grant.id
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise
        self.first_grant = (key, epoch.epoch)
        self.grant = epoch
        return True

    async def allowed(self) -> bool:
        if self._stopped or (self.cancel is not None and self.cancel.is_set()):
            return False
        # Retry once on a concurrent commit (possibly unrelated). Fail closed
        # under continued contention. No awaits between the final checks and return.
        for _ in range(2):
            revision = _commit_revision
            async with AsyncSession(bind=self.session.bind) as reader:
                current = await PreferencesService(reader).get()
                grant = await authority(reader, self.account_id, self.provider, self.disclosure)
            account = await self.mail.current_account()
            if revision == _commit_revision:
                break
        else:
            self._stopped = True
            return False
        self._stopped = (
            self._stopped
            or (self.cancel is not None and self.cancel.is_set())
            or account is None
            or self.identity != (account.provider.value, account.provider_account_id)
            or self.grant != grant
            or current.revision != self.preferences.revision
            or current.analysis_mode != self.preferences.analysis_mode
        )
        return not self._stopped
