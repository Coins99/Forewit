"""Compare prepare-first and early reuse through Gmail, a real brief and a fresh database."""

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.domain.briefs import BriefRunResult, BriefStatus, TransmissionPreview
from mailbrief.providers.gmail.client import MESSAGES_URL, THREADS_URL, GmailClient
from mailbrief.providers.gmail.provider import GmailProvider
from mailbrief.services.brief import compose_brief
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.actions import ActionRepository
from mailbrief.storage.database import Database
from mailbrief.storage.repositories import AccountRepository, MessageRepository
from mailbrief.storage.tables import ActionTable, AnalysisTable, DigestItemTable
from tests.unit.providers.gmail.body_fixtures import encode, message, part
from tests.unit.providers.gmail.metadata_fixtures import (
    ACCOUNT,
    NOW,
    FakeSession,
    metadata,
    no_sleep,
)
from tests.unit.services.ai_fakes import FakeAIProvider, answer_all

logger = logging.getLogger(__name__)
IDS = ("m0", "m1", "m2", "m3")
TEXT = "Please approve the budget before your next visit. Finance is waiting."


@dataclass
class Consent:
    previews: list[TransmissionPreview] = field(default_factory=list)

    async def confirm(self, preview: TransmissionPreview) -> bool:
        self.previews.append(preview)
        return True


@dataclass
class Mailbox:
    """Only external boundary stubbed. All text bodies use a separate MIME text part."""

    texts: dict[str, str] = field(
        default_factory=lambda: {
            key: "Cancel the budget. It is no longer needed."
            if key == "m1"
            else f"{TEXT} Ref {key}."
            for key in IDS
        }
    )
    revisions: dict[str, str | None] = field(default_factory=lambda: dict.fromkeys(IDS, "10"))
    read: set[str] = field(default_factory=set)
    changed_on_read: dict[str, str] = field(default_factory=dict)
    metadata: list[str] = field(default_factory=list)
    full: list[str] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)

    def reset_counts(self) -> None:
        self.metadata.clear()
        self.full.clear()
        self.parts.clear()

    def _metadata(self, key: str) -> dict[str, object]:
        result = metadata(key, received=NOW - timedelta(minutes=10 - IDS.index(key)))
        if key == "m1":
            result["threadId"] = "thread_m0"
        if revision := self.revisions[key]:
            result["historyId"] = revision
        if key in self.read:
            result["labelIds"] = ["IMPORTANT", "INBOX"]
        return result

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        url = str(request.url.copy_with(query=None))
        if url == f"{THREADS_URL}/thread_m0":
            assert request.url.params["format"] == "metadata"
            assert "historyId" in request.url.params["fields"]
            self.metadata.append("thread_m0")
            messages = [self._metadata(key) for key in ("m0", "m1")]
            return httpx.Response(200, json={"id": "thread_m0", "messages": messages})
        assert url.startswith(MESSAGES_URL)
        if url == MESSAGES_URL:
            self.metadata.append("list")
            return httpx.Response(200, json={"messages": [{"id": key} for key in self.texts]})
        key, *tail = url.removeprefix(MESSAGES_URL + "/").split("/")
        text = self.texts[key]
        size = len(text.encode())
        if tail:
            assert tail == ["attachments", "plain"]
            self.parts.append(key)
            return httpx.Response(200, json={"size": size, "data": encode(text)})
        assert "historyId" in request.url.params["fields"]
        if request.url.params["format"] == "metadata":
            self.metadata.append(key)
            return httpx.Response(200, json=self._metadata(key))
        assert request.url.params["format"] == "full"
        self.full.append(key)
        result = message(part("text/plain", attachment_id="plain", size=size), key)
        if revision := self.revisions[key]:
            result["historyId"] = revision
        if key in self.changed_on_read:
            result["historyId"] = self.changed_on_read[key]
        if key in self.read:
            result["labelIds"] = ["IMPORTANT", "INBOX"]
        return httpx.Response(200, json=result)


async def seed_owner_task(session: AsyncSession) -> None:
    account = await AccountRepository(session).get_by_email(ACCOUNT.email_address)
    assert account is not None
    source = await MessageRepository(session).get_by_provider_message_id(account.id, "m0")
    assert source is not None
    actions = ActionRepository(session)
    row = await actions.add_action(
        ActionTable(
            public_id="00000000-0000-4000-8000-000000000001",
            title="Approve the budget",
            ownership="mine",
            status="open",
            deadline_precision="none",
            created_at_utc=NOW,
            updated_at_utc=NOW,
            revision=1,
        )
    )
    await actions.add_source(row.id, source, account)
    await session.commit()


async def snapshot(session: AsyncSession, run: BriefRunResult) -> tuple[object, ...]:
    assert run.status is BriefStatus.SAVED and run.digest and run.coverage
    linked = await session.execute(
        select(
            DigestItemTable.position,
            AnalysisTable.input_hash,
            AnalysisTable.summary,
            AnalysisTable.evidence,
            AnalysisTable.events_json,
        )
        .join(AnalysisTable, AnalysisTable.id == DigestItemTable.analysis_id)
        .order_by(DigestItemTable.position)
    )
    rows = linked.all()
    assert len(rows) == len(run.digest.items)
    owner = await session.execute(
        select(ActionTable.title, ActionTable.status, ActionTable.revision)
    )
    pending = await ProposalService(session, clock=lambda: NOW).pending()
    return (
        run.status,
        run.derivation,
        run.proposals_created,
        run.coverage,
        run.digest.model_dump(exclude={"generated_at_utc"}),
        tuple(rows),
        tuple(owner),
        tuple((p.action_public_id, p.provider_message_id, p.kind) for p in pending),
    )


async def repeat(path: Path, early: bool) -> list[tuple[object, ...]]:
    database = Database.from_path(path)
    await database.create_schema_for_tests()
    box = Mailbox()
    results = []
    try:
        async with (
            database.session() as session,
            httpx.AsyncClient(transport=httpx.MockTransport(box)) as http,
        ):
            auth = FakeSession()
            gmail = GmailProvider(auth, GmailClient(http, auth, sleep=no_sleep))
            answer = answer_all(
                events=(
                    {"kind": "cancelled", "object_text": "budget", "evidence": "Cancel the budget"},
                )
            )
            model = FakeAIProvider([answer, answer])
            gate = Consent()
            service = compose_brief(
                session,
                gmail,
                model,
                Settings(ai_early_reuse=early, ai_batch_size=5, ai_body_character_limit=4000),
                consent_gate=gate,
                clock=lambda: NOW,
            )

            async def generate(case: str, misses: tuple[str, ...], sent: int) -> BriefRunResult:
                box.reset_counts()
                before = model.calls
                run = await service.generate(tz_key="UTC")
                logger.info(
                    "parity early=%s case=%s stats=%s", early, case, run.stats.model_dump_json()
                )
                expected = sorted(misses if early else IDS)
                tracked = [] if case == "cold" else ["thread_m0"]
                assert sorted(box.metadata) == sorted(["list", *IDS, *tracked])
                assert sorted(box.full) == sorted(box.parts) == expected
                assert run.stats.metadata_reads == len(box.metadata)
                assert run.stats.full_reads == run.stats.part_reads == len(expected)
                assert run.stats.preflight_hits == len(IDS) - len(expected)
                assert run.stats.hash_hits == len(expected) - sent - len(box.changed_on_read)
                assert run.stats.unique_sent == sent
                assert run.stats.provider_attempts == model.calls - before
                assert sum(map(len, model.batches[before:])) == sent
                results.append(await snapshot(session, run))
                return run

            automatic = await service.generate(tz_key="UTC", automatic=True)
            assert automatic.status is BriefStatus.READY_FOR_REVIEW and automatic.ready == 4
            assert box.metadata and not box.full and not box.parts
            assert model.calls == 0 and not gate.previews

            cold = await generate("cold", IDS, 4)
            assert cold.proposals_created == 0
            await seed_owner_task(session)
            warm = await generate("warm", (), 0)
            assert warm.proposals_created == 1
            (pending,) = await ProposalService(session, clock=lambda: NOW).pending()
            assert pending.provider_message_id == "m1"

            box.revisions["m2"] = "11"
            box.texts["m2"] += " Corrected amount."
            changed = await generate("mixed", ("m2",), 1)
            assert changed.coverage and changed.coverage.reused == 3
            assert model.batches[-1][0].body_text == box.texts["m2"]
            assert gate.previews[-1].message_count == 1
            assert gate.previews[-1].reused_count == 3

            box.revisions["m3"] = "12"
            box.read.add("m3")
            refreshed = await generate("label", ("m3",), 0)
            assert refreshed.coverage and refreshed.coverage.reused == 4
            await generate("revalidated", (), 0)

            box.revisions["m0"] = None
            await generate("missing", ("m0",), 0)
            await generate("missing_again", ("m0",), 0)

            # A body read racing metadata cannot authorize reuse or a new model request.
            box.revisions["m0"] = "15"
            box.changed_on_read["m0"] = "16"
            stale = await generate("changed_on_read", ("m0",), 0)
            assert stale.stats.misses["changed"] == 1
            assert stale.coverage and stale.coverage.failed == 1
            assert model.calls == 2
    finally:
        await database.dispose()
    return results


async def test_manual_gmail_reads_and_owner_outcomes_have_parity(tmp_path: Path) -> None:
    before = await repeat(tmp_path / "prepare.sqlite3", early=False)
    after = await repeat(tmp_path / "preflight.sqlite3", early=True)
    assert before == after
