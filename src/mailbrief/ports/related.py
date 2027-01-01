"""Experimental candidate ranking. The exact result list is authoritative."""

from dataclasses import dataclass
from typing import Protocol

from mailbrief.domain.search import SearchHit


@dataclass(frozen=True, slots=True, repr=False)
class MailScope:
    dataset: str
    provider_account_id: str
    email: str


class RelatedMail(Protocol):
    """One instance belongs to one open dataset. Shut it down before restoring a backup."""

    async def supplement(
        self, scope: MailScope, query: str, exact: tuple[SearchHit, ...], limit: int
    ) -> tuple[SearchHit, ...]: ...

    def invalidate(self) -> None: ...

    async def close(self) -> None: ...
