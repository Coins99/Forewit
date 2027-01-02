"""Replay the labelled v1 streams through a real SQLite brief with fake I/O only."""

import asyncio
import hashlib
import json
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.domain.actions import ActionProposal, ProposalState
from mailbrief.domain.analysis import (
    AnalysisRequest,
    AnalysisResponse,
    FollowUpCandidate,
    FollowUpKind,
)
from mailbrief.domain.bodies import BodySource, MessageBody
from mailbrief.domain.briefs import BriefStatus
from mailbrief.domain.messages import AccountIdentity, EmailContact, NormalizedMessage, ProviderKind
from mailbrief.ports.dispatch import before_attempt
from mailbrief.ports.threads import ThreadSnapshot
from mailbrief.services.assent import confirmed_deadlines, verify_reply
from mailbrief.services.brief import CONSENT_DISCLOSURE_VERSION, compose_brief
from mailbrief.services.history import BriefHistory, coverage_line
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.actions import ActionRepository
from mailbrief.storage.repositories import AccountRepository, ConsentRepository, MessageRepository
from mailbrief.storage.tables import AccountTable, ActionTable, AnalysisTable
from mailbrief.ui.proposals_view import effect_text
from tests.factories import make_message
from tests.unit.services.ai_fakes import FakeAIProvider, good_candidate
from tests.unit.services.test_brief_service import FailingProposals, RecordingGate, build
from tests.unit.services.test_sync import FakeEmailProvider

SEED = Path(__file__).resolve().parents[2] / "scripts/forewit_eval/Forewit_Task_Scenarios.json"
DATA = json.loads(SEED.read_bytes())
SINGLE_CHANGE = [
    case for case in DATA["cases"] if case["id"] not in {"two_changes", "reply_needs_history"}
]
ZONE = ZoneInfo(DATA["conventions"]["time_zone"])
SOURCE = datetime(2027, 1, 1, 14, tzinfo=UTC)
type Record = dict[str, Any]


def test_fixture_contract() -> None:
    assert hashlib.sha256(SEED.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == (
        "5e56808fdb33d1bf27f367a62156f0960a78a4930740cccbf59d2b3af20b59e6"
    )
    assert DATA["version"] == 1 and len(DATA["cases"]) == 18
    assert len(SINGLE_CHANGE) == 16
    assert sum(len(case["expected"]["active_proposals"]) for case in SINGLE_CHANGE) == 7
    assert {op["type"] for case in DATA["cases"] for op in case["stream"]} == {
        "email",
        "start_candidate",
        "finish_candidate",
        "owner_edit",
        "set_clock",
        "queue_approved_cloud_request",
        "revoke_permission",
        "attempt_dispatch",
    }


def identity(key: str) -> AccountIdentity:
    return AccountIdentity(
        provider=ProviderKind.GMAIL,
        provider_account_id=key,
        email_address="owner@example.com" if key == "A" else "other@example.com",
    )


class Mail(FakeEmailProvider):
    def __init__(
        self, key: str, messages: list[NormalizedMessage], texts: dict[str, str] | None = None
    ) -> None:
        super().__init__([messages])
        self.key = key
        self.texts = texts or {}
        self.reads = 0

    async def current_account(self) -> AccountIdentity:
        return identity(self.key)

    async def fetch_thread(
        self, provider_thread_id: str, *, review_reply: bool = False
    ) -> ThreadSnapshot:
        return ThreadSnapshot(
            messages=tuple(
                sorted(
                    (m for m in self.pages[0] if m.conversation_id == provider_thread_id),
                    key=lambda m: m.received_at_utc,
                )
            )
        )

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
        self.reads += 1
        return MessageBody(
            provider_message_id=provider_message_id,
            provider_account_id=self.key,
            provider_revision="1",
            labels_known=True,
            label_fingerprint="inbox",
            text=self.texts[provider_message_id],
            source=BodySource.PLAIN,
            single_plain_part=True,
        )

    @property
    def provider_kind(self) -> ProviderKind:
        return ProviderKind.GMAIL

    async def connect(self) -> AccountIdentity:
        return identity(self.key)


def message(op: Record) -> NormalizedMessage:
    sent = op.get("sent", False)
    return make_message(
        provider=ProviderKind.GMAIL,
        provider_account_id=op["account"],
        provider_message_id=op["id"],
        provider_revision="1",
        labels_known=True,
        label_fingerprint="inbox",
        conversation_id=op["thread"],
        is_sent=sent,
        is_in_inbox=not sent,
        internet_message_id=f"<{op['id']}@example.com>",
        direct_parent_id=f"<{op['in_reply_to']}@example.com>" if "in_reply_to" in op else None,
        body_preview=op.get("text", ""),
        to_recipients=(EmailContact(address="lead@example.com" if sent else "owner@example.com"),),
        subject="Re: Project",
        sender=EmailContact(address=op["from"]),
        received_at_utc=datetime.fromisoformat(op["received"]).astimezone(UTC),
        web_link=f"https://mail.google.com/mail/u/#all/{op['id']}",
    )


async def seed(session: AsyncSession, tasks: list[Record]) -> tuple[AccountTable, dict[str, str]]:
    account = await AccountRepository(session).upsert(identity("A"))
    ids = {}
    actions = ActionRepository(session)
    for task in tasks:
        public_id = str(uuid5(NAMESPACE_URL, "forewit.test/" + task["id"]))
        ids[task["id"]] = public_id
        waiting = task["owner"] == "other"
        row = await actions.add_action(
            ActionTable(
                public_id=public_id,
                title=task["title"],
                ownership="waiting_for" if waiting else "mine",
                waiting_since_utc=SOURCE if waiting else None,
                status=task["status"],
                deadline_precision="date",
                deadline_text=task["due"],
                deadline_origin="email",
                deadline_date=date.fromisoformat(task["due"]),
                deadline_timezone=ZONE.key,
                created_at_utc=SOURCE,
                updated_at_utc=SOURCE,
                revision=task["revision"],
            )
        )
        original = message(
            {
                "id": "source-" + task["id"],
                "thread": task["thread"],
                "account": "A",
                "from": "lead@example.com",
                "received": SOURCE.isoformat(),
            }
        )
        (saved,) = await MessageRepository(session).upsert_messages(account.id, [original])
        await actions.add_source(row.id, saved, account)
    await session.commit()
    return account, ids


def candidates(body: str) -> list[FollowUpCandidate]:
    """Propose substrings even under negation. No access to tasks, labels or case IDs."""
    events = []
    for match in re.finditer(
        r"cancel (?:the (?:Alpha )?slides|that one)|slides are cancelled", body, re.I
    ):
        events.append(
            FollowUpCandidate(
                kind=FollowUpKind.CANCELLED,
                object_text="slides" if "slides" in match[0] else "that one",
                evidence=match[0],
            )
        )
    for match in re.finditer(
        r"(budget|slides)[^.!?]*?(due (January (1[12]), 2027|tomorrow))", body
    ):
        events.append(
            FollowUpCandidate(
                kind=FollowUpKind.NEW_DEADLINE,
                object_text=match[1],
                evidence=match[2],
                deadline_text=match[3],
                deadline_date=f"2027-01-{match[4] or '05'}",
            )
        )
    if "Here is the revised contract" in body:
        events.append(
            FollowUpCandidate(
                kind=FollowUpKind.DELIVERED,
                object_text="revised contract",
                evidence="Here is the revised contract",
            )
        )
    return events


class Inference(FakeAIProvider):
    def __init__(self, pause: bool = False, queued: bool = False) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.queued = queued
        if not pause:
            self.release.set()

    async def analyze(self, requests: Sequence[AnalysisRequest]) -> AnalysisResponse:
        self.entered.set()
        await self.release.wait()
        if self.queued:
            await before_attempt()
        self.batches.append(tuple(requests))
        return AnalysisResponse(
            candidates=tuple(good_candidate(r, events=candidates(r.body_text)) for r in requests)
        )


async def decisions(session: AsyncSession, proposals: Sequence[ActionProposal]) -> None:
    """Owner choices survive reloading the service after each operation."""
    budget = next(p for p in proposals if p.kind is FollowUpKind.NEW_DEADLINE)
    slides = next(p for p in proposals if p.kind is FollowUpKind.CANCELLED)
    assert "January 11" in budget.evidence and "slides" in slides.evidence
    changed = await ProposalService(session).apply(budget.id, budget.action_revision)
    assert changed.deadline_date == date(2027, 1, 11)
    assert [p.id for p in await ProposalService(session).pending()] == [slides.id]
    await ProposalService(session).dismiss(slides.id)
    assert not await ProposalService(session).pending()
    restored = await ProposalService(session).undo_apply(budget.id, changed.revision)
    assert restored.deadline_date == date(2027, 1, 5)
    assert (await ProposalService(session).get(slides.id)).state is ProposalState.DISMISSED
    assert [p.id for p in await ProposalService(session).pending()] == [budget.id]


async def intervene(
    session: AsyncSession, account_id: int, ids: dict[str, str], op: Record
) -> None:
    async with AsyncSession(bind=session.bind) as writer:
        if op["type"] == "owner_edit":
            row = await writer.scalar(
                select(ActionTable).where(ActionTable.public_id == ids[op["task"]])
            )
            assert row is not None
            row.status, row.revision = op["status"], op["revision"]
            row.completed_at_utc = datetime(2027, 1, 4, 16, tzinfo=UTC)
        elif op["type"] == "email":
            await MessageRepository(writer).upsert_messages(account_id, [message(op)])
        else:
            assert op["type"] == "revoke_permission"
            assert await ConsentRepository(writer).revoke_all(account_id, "fake", SOURCE) == 1
        await writer.commit()


@pytest.mark.parametrize("case", DATA["cases"], ids=[case["id"] for case in DATA["cases"]])
async def test_stream(session: AsyncSession, case: Record) -> None:
    await replay(session, case, early_reuse=True, single_change=False)


@pytest.mark.parametrize("early_reuse", [False, True], ids=["GA", "GB"])
@pytest.mark.parametrize("case", SINGLE_CHANGE, ids=[case["id"] for case in SINGLE_CHANGE])
async def test_single_change_stream(session: AsyncSession, case: Record, early_reuse: bool) -> None:
    """Exercise the earlier contracts on today's services, without any plural inputs."""
    await replay(session, case, early_reuse=early_reuse, single_change=True)


async def replay(
    session: AsyncSession, case: Record, *, early_reuse: bool, single_change: bool
) -> None:
    owner, ids = await seed(session, case["initial_tasks"])
    account_id = owner.id
    seen: dict[str, NormalizedMessage] = {}
    texts: dict[str, str] = {}
    stream = list(case["stream"])
    now = datetime.fromisoformat(DATA["conventions"]["start"])
    attempts = 0
    while stream:
        op = stream.pop(0)
        if op["type"] == "set_clock":
            now = datetime.fromisoformat(op["instant"])
            continue
        assert op["type"] == "email"
        now = max(now, datetime.fromisoformat(op["received"]))
        if op.get("sent"):
            await MessageRepository(session).upsert_messages(
                account_id, [message(op).model_copy(update={"is_sent": True, "is_in_inbox": False})]
            )
            await session.commit()
            continue
        seen[op["id"]] = message(op)
        texts[op["id"]] = op["text"]
        if single_change:
            assert len(candidates(op["text"])) <= 1
        marker = stream[0]["type"] if stream else ""
        queued = marker == "queue_approved_cloud_request"
        pause = queued or marker == "start_candidate"
        if queued:
            await ConsentRepository(session).grant(
                account_id, "fake", CONSENT_DISCLOSURE_VERSION, SOURCE
            )
            await session.commit()
        ai = Inference(pause, queued)
        mail = Mail(op["account"], list(seen.values()), texts)
        service = compose_brief(
            session,
            mail,
            ai,
            Settings(ai_early_reuse=early_reuse, ai_batch_size=5, ai_body_character_limit=4000),
            consent_gate=RecordingGate(True),
            clock=partial(now.astimezone, UTC),
        )
        task = asyncio.create_task(service.generate(tz_key=ZONE.key))
        if pause:
            start = stream.pop(0)
            assert start["source"] == op["id"]
            async with asyncio.timeout(20):
                try:
                    await ai.entered.wait()
                    await intervene(session, account_id, ids, stream.pop(0))
                    finish = stream.pop(0)
                    assert finish["type"] == ("attempt_dispatch" if queued else "finish_candidate")
                    assert finish["source"] == op["id"]
                finally:
                    ai.release.set()
        result = await task
        assert result.status is (BriefStatus.CANCELLED if queued else BriefStatus.SAVED)
        attempts += ai.calls
        if single_change:
            stored = await session.scalars(select(AnalysisTable.events_json))
            for payload in stored:
                if payload is not None:
                    events = payload["events"]
                    assert isinstance(events, list) and len(events) <= 1
        if not early_reuse:
            assert result.stats.preflight_hits == 0
        if case["id"] == "duplicate" and not stream:
            assert ai.calls == 0
            assert mail.reads == result.stats.hash_hits == int(not early_reuse)
            assert result.stats.preflight_hits == int(early_reuse)
        if case["expected"].get("needs_clarification"):
            assert result.digest is not None
            assert sum(bool(i.clarification) for i in result.digest.items) == 1
    expected = case["expected"]
    pending = await ProposalService(session).pending()
    actual = {
        (p.action_public_id, p.kind.value, p.provider_message_id, p.deadline_date) for p in pending
    }
    targets = {
        (
            ids[r["task"]],
            r["kind"],
            r["source"],
            date.fromisoformat(r["date"]) if "date" in r else None,
        )
        for r in expected["active_proposals"]
    }
    if expected.get("requires_new_evidence_contract"):
        # The frozen v1 fixture predates the distinction between proposals and
        # confirmations. Its final case describes the latter, never an Apply action.
        expected_confirmations, targets = targets, set()
        observed_confirmations = set()
        # Ordinary briefs must abstain. A separately approved local review can use both
        # direct sources, as read-only context only. No owner question reaches the model.
        assert not pending
        assert all(
            request.body_text != case["stream"][0]["text"]
            for batch in ai.batches
            for request in batch
        )
        review = Mail(
            "A",
            [message(op) for op in case["stream"]],
            {op["id"]: op["text"] for op in case["stream"]},
        )
        for public_id in ids.values():
            await verify_reply(session, review, task_id=public_id, approved=True)
            async with AsyncSession(bind=session.bind) as reopened:
                confirmations = await confirmed_deadlines(
                    reopened, provider=ProviderKind.GMAIL, account_id="A", task_id=public_id
                )
            for item in confirmations:
                assert [item.question.message_id, item.reply.message_id] == expected[
                    "requires_sources"
                ]
                assert item.reply.excerpts == ("agreed",)
                observed_confirmations.add(
                    (public_id, "new_deadline", item.reply.message_id, item.deadline_date)
                )
        assert observed_confirmations == expected_confirmations
        assert review.reads == 2
        assert not await ProposalService(session).pending()
    else:
        assert len(pending) == len(targets)
    assert actual == targets
    assert all(p.provider_message_id not in expected.get("superseded", []) for p in pending)
    if "cloud_requests" in expected:
        assert attempts == expected["cloud_requests"]
    if case["id"] == "duplicate":
        assert attempts == 1
    if "display_relative_due" in expected:
        today = now.astimezone(ZONE).date()
        assert pending[0].deadline_date == today
        assert expected["display_relative_due"] in effect_text(pending[0], ZONE, today=today)
    rows = list(
        await session.scalars(select(ActionTable).execution_options(populate_existing=True))
    )
    assert len(rows) == len(ids)
    for initial in case["initial_tasks"]:
        row = next(t for t in rows if t.public_id == ids[initial["id"]])
        assert row.title == initial["title"] and row.deadline_date == date.fromisoformat(
            initial["due"]
        )
        assert row.status == expected.get("final_task_status", initial["status"])
        assert row.revision == (2 if "final_task_status" in expected else initial["revision"])
    if case["id"] == "two_changes":
        await decisions(session, pending)
        async with AsyncSession(bind=session.bind, expire_on_commit=False) as reopened:
            (remaining,) = await ProposalService(reopened).pending()
            assert remaining.action_public_id == ids["budget"]
            assert remaining.deadline_date == date(2027, 1, 11)


@pytest.mark.parametrize("early_reuse", [False, True], ids=["GA", "GB"])
@pytest.mark.parametrize("stale", [False, True])
async def test_reopen_interrupted_digest_without_transport(
    session: AsyncSession, stale: bool, early_reuse: bool
) -> None:
    case = DATA["cases"][0]
    owner, ids = await seed(session, case["initial_tasks"])
    owner_id = owner.id
    op = case["stream"][0]
    received = datetime.fromisoformat(op["received"]).astimezone(UTC)
    ai = Inference()
    saved = await build(
        session,
        ai,
        RecordingGate(True),
        email=Mail("A", [message(op)]),
        texts={op["id"]: op["text"]},
        clock=lambda: received,
        proposals=FailingProposals(session),
        early_reuse=early_reuse,
    ).generate(tz_key=ZONE.key)
    assert saved.status is BriefStatus.SAVED and saved.derivation == "failed"
    assert saved.digest and not await ProposalService(session).pending()
    if stale:
        await intervene(
            session,
            owner_id,
            ids,
            {"type": "owner_edit", "task": "slides", "status": "completed", "revision": 2},
        )
    for _ in range(2):
        async with AsyncSession(bind=session.bind, expire_on_commit=False) as fresh:
            brief = await BriefHistory(fresh).get("owner@example.com", saved.digest.local_date)
            assert brief and brief.items == saved.digest.items
            assert brief.updates_need_review == stale
            assert ("Action updates need review" in coverage_line(brief)) == stale
            pending = await ProposalService(fresh).pending()
            assert len(pending) == int(not stale)
    assert ai.calls == 1
