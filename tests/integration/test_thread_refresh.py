"""Thread and body observations around a saved brief with a pending cancellation."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import NamedTuple

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.briefs import BriefStatus
from mailbrief.domain.digests import SyncProgress, SyncStage
from mailbrief.providers.gmail.client import MESSAGES_URL, THREADS_URL, GmailClient
from mailbrief.providers.gmail.provider import GmailProvider
from mailbrief.services.analysis import AnalysisService
from mailbrief.services.application import ApplicationService
from mailbrief.services.bodies import BodyService
from mailbrief.services.brief import BriefService
from mailbrief.services.digest import DigestService
from mailbrief.services.proposals import ProposalService
from mailbrief.services.threads import ThreadService
from mailbrief.storage.repositories import AccountRepository, MessageRepository, SyncRunRepository
from mailbrief.storage.tables import AccountTable, MessageTable, ThreadCoverageTable
from tests.integration.test_gmail_preflight import Consent, Mailbox, seed_owner_task
from tests.unit.providers.gmail.body_fixtures import message, part
from tests.unit.providers.gmail.metadata_fixtures import (
    ACCOUNT,
    NOW,
    FakeSession,
    metadata,
    no_sleep,
)
from tests.unit.services.ai_fakes import FakeAIProvider, answer_all


def entry(key: str, minutes: int, *, inbox: bool = True) -> dict[str, object]:
    item = metadata(key, received=NOW - timedelta(minutes=minutes), inbox=inbox)
    return dict(item, threadId="thread_m0", historyId="10")


class ThreadMailbox(Mailbox):
    def __init__(self) -> None:
        super().__init__()
        self.texts = {key: self.texts[key] for key in ("m0", "m1")}
        self.thread = [entry("m0", 10), entry("m1", 9)]
        self.discard_on_read: str | None = None
        self.discard_on_metadata = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == f"{THREADS_URL}/thread_m0":
            return httpx.Response(200, json={"id": "thread_m0", "messages": self.thread})
        if url == f"{MESSAGES_URL}/later":
            body = message(part("text/plain", "Thank you for your help with the budget."), "later")
            return httpx.Response(
                200, json=dict(body, labelIds=["UNREAD", "IMPORTANT"], historyId="10")
            )
        if (
            self.discard_on_metadata
            and url == f"{MESSAGES_URL}/m1"
            and request.url.params["format"] == "metadata"
        ):
            return httpx.Response(200, json={"id": "m1", "labelIds": ["TRASH"]})
        if (
            self.discard_on_read
            and url == f"{MESSAGES_URL}/m1"
            and request.url.params["format"] == "full"
        ):
            return httpx.Response(200, json={"id": "m1", "labelIds": [self.discard_on_read]})
        return super().__call__(request)


class Refresh(NamedTuple):
    box: ThreadMailbox
    owner: AccountTable
    brief: BriefService
    threads: ThreadService
    proposals: ProposalService
    model: FakeAIProvider


@pytest.fixture
async def refresh(session: AsyncSession) -> AsyncIterator[Refresh]:
    box = ThreadMailbox()
    async with httpx.AsyncClient(transport=httpx.MockTransport(box)) as http:
        auth = FakeSession()
        gmail = GmailProvider(auth, GmailClient(http, auth, sleep=no_sleep))
        threads = ThreadService(session, gmail)
        event = {"kind": "cancelled", "object_text": "budget", "evidence": "Cancel the budget"}
        model = FakeAIProvider([answer_all(events=(event,))])
        accounts = AccountRepository(session)
        brief = BriefService(
            session=session,
            application=ApplicationService(
                gmail,
                MessageRepository(session),
                SyncRunRepository(session),
                accounts,
                threads=threads,
            ),
            bodies=BodyService(gmail),
            analysis=AnalysisService(session, model),
            digests=DigestService(session),
            consent_gate=Consent(),
            clock=lambda: NOW,
        )
        assert (await brief.generate(tz_key="UTC")).digest
        await seed_owner_task(session)
        assert (await brief.generate(tz_key="UTC")).proposals_created == 1
        proposals = ProposalService(session, clock=lambda: NOW)
        (pending,) = await proposals.pending()
        assert pending.provider_message_id == "m1"
        owner = await accounts.get_by_email(ACCOUNT.email_address)
        assert owner is not None
        yield Refresh(box, owner, brief, threads, proposals, model)


async def test_missing_support_and_unmappable_replies_hold_until_confirmed(
    session: AsyncSession, refresh: Refresh
) -> None:
    box, owner, _, threads, proposals, _ = refresh
    before = await proposals.pending()
    missing = box.thread.pop()
    assert (await threads.check(owner)).checked == 1
    assert await session.scalar(select(ThreadCoverageTable.complete))
    assert not await proposals.pending()
    box.thread.extend([missing, dict(entry("bad", 1), payload=None)])
    assert (await threads.check(owner)).failed == 1
    assert not await session.scalar(select(ThreadCoverageTable.complete))
    assert not await proposals.pending()
    box.thread.pop()
    await threads.check(owner)
    assert await proposals.pending() == before


async def test_removed_blocker_releases_only_its_own_hold(refresh: Refresh) -> None:
    box, owner, _, threads, proposals, _ = refresh
    before = await proposals.pending()
    box.thread.extend([entry("one", 2), entry("two", 1)])
    await threads.check(owner)
    assert not await proposals.pending()
    for item, label in zip(box.thread[-2:], ("TRASH", "SPAM"), strict=True):
        item["labelIds"] = [label]
        assert (await threads.check(owner)).removed == 1
        if label == "TRASH":
            assert not await proposals.pending()
    assert await proposals.pending() == before


async def test_conflicting_revisions_defer_body_even_after_full_read(refresh: Refresh) -> None:
    box, _, brief, _, _, model = refresh
    box.thread[1]["historyId"] = "11"
    box.changed_on_read["m1"] = "12"
    box.texts["m1"] += " Correction, keep the budget."
    run = await brief.generate(tz_key="UTC")
    assert run.coverage and run.coverage.failed == 1
    assert run.stats.misses["changed"] == 1
    assert model.calls == 1


@pytest.mark.parametrize("label", ["TRASH", "SPAM"])
async def test_discard_during_full_read_invalidates_proposal(refresh: Refresh, label: str) -> None:
    box, _, brief, _, proposals, _ = refresh
    box.revisions["m1"] = "11"
    box.thread[1]["historyId"] = "11"
    box.discard_on_read = label
    run = await brief.generate(tz_key="UTC")
    assert run.coverage and run.coverage.skipped == 1
    assert not await proposals.pending()


async def test_discard_during_day_sync_removes_support_before_thread_read(
    session: AsyncSession, refresh: Refresh
) -> None:
    box, owner, brief, _, proposals, _ = refresh
    box.discard_on_metadata = True
    box.thread.pop()
    await brief.generate(tz_key="UTC")
    assert await MessageRepository(session).get_by_provider_message_id(owner.id, "m1") is None
    assert not await proposals.pending()


async def test_discard_on_partial_read_waits_for_complete_refresh(refresh: Refresh) -> None:
    box, owner, _, threads, proposals, _ = refresh
    before = await proposals.pending()
    box.thread.append(entry("later", 2))
    await threads.check(owner)
    assert not await proposals.pending()
    box.thread[-1]["labelIds"] = ["TRASH"]
    box.thread.append(dict(entry("bad", 1), payload=None))
    assert (await threads.check(owner)).removed == 1
    assert not await proposals.pending()
    del box.thread[-2:]
    await threads.check(owner)
    assert await proposals.pending() == before


async def test_recache_as_sent_invalidates_evicted_support(
    session: AsyncSession, refresh: Refresh
) -> None:
    box, owner, _, threads, proposals, _ = refresh
    await session.execute(delete(MessageTable).where(MessageTable.provider_message_id == "m1"))
    await session.commit()
    assert await proposals.pending()
    box.thread[1]["labelIds"] = ["SENT"]
    await threads.check(owner)
    assert not await proposals.pending()


async def test_interrupted_archived_reply_can_complete_without_resending(refresh: Refresh) -> None:
    box, _, brief, _, proposals, model = refresh
    before = await proposals.pending()
    box.thread.append(entry("later", 1, inbox=False))
    model.script.append(answer_all())
    cancel = asyncio.Event()

    def stop(update: SyncProgress) -> None:
        if update.stage == SyncStage.ASSEMBLING:
            cancel.set()

    stopped = await brief.generate(tz_key="UTC", progress=stop, cancel=cancel)
    assert stopped.status is BriefStatus.CANCELLED
    assert not await proposals.pending()
    assert model.calls == 2
    completed = await brief.generate(tz_key="UTC")
    assert completed.status is BriefStatus.SAVED
    assert model.calls == 2
    assert await proposals.pending() == before
