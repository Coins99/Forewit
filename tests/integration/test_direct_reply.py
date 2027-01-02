"""Explicit local review. No real mailbox, credential, AI grant or task mutation."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.diagnostics import gmail
from mailbrief.domain.bodies import BodySource, MessageBody
from mailbrief.domain.messages import AccountIdentity, EmailContact, NormalizedMessage, ProviderKind
from mailbrief.domain.preferences import PreferencesEdit
from mailbrief.ports.threads import ThreadSnapshot
from mailbrief.providers.gmail.client import MESSAGES_URL, THREADS_URL, GmailClient
from mailbrief.providers.gmail.provider import GmailProvider
from mailbrief.services.assent import confirmed_deadlines, forget_review, verify_reply
from mailbrief.services.evidence import task_evidence
from mailbrief.services.preferences import PreferencesService
from mailbrief.services.threads import ThreadService
from mailbrief.storage.backup import create_backup
from mailbrief.storage.migrate import migrated_database
from mailbrief.storage.recovery import restore_backup
from mailbrief.storage.repositories import MessageRepository
from mailbrief.storage.tables import AccountTable, ActionTable, ReplyEvidenceTable
from mailbrief.storage.thread_state import reconcile_support, set_coverage
from tests.integration.test_brief_replay import DATA, Mail, identity, message, seed
from tests.unit.providers.gmail.body_fixtures import part
from tests.unit.providers.gmail.metadata_fixtures import FakeSession
from tests.unit.storage.test_recovery import query

CASE = next(s for s in DATA["cases"] if s["id"] == "reply_needs_history")
QUESTION, REPLY = (message(op) for op in CASE["stream"])


@pytest.mark.parametrize("conflicting_alternative", [False, True])
async def test_gmail_adapter_fetches_the_two_sources_only_on_review(
    session: AsyncSession,
    conflicting_alternative: bool,
) -> None:
    class Login(FakeSession):
        async def connect(self, *, silent_only: bool = False) -> AccountIdentity:
            return identity("A")

    account, ids = await seed(session, CASE["initial_tasks"])
    reads: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        url = str(request.url.copy_with(query=None))
        headers = request.url.params.get_list("metadataHeaders")
        items = []
        for m in (QUESTION, REPLY):
            labels = ["SENT"] if m.is_sent else ["INBOX"]
            if url == f"{MESSAGES_URL}/{m.provider_message_id}":
                reads.append(m.provider_message_id)
                payload = part("text/plain", m.body_preview)
                if conflicting_alternative and m is REPLY:
                    payload = part(
                        "multipart/alternative",
                        parts=[payload, part("text/html", "<p>No, keep January 8.</p>")],
                    )
                return httpx.Response(
                    200,
                    json={
                        "id": m.provider_message_id,
                        "historyId": "10",
                        "labelIds": labels,
                        "payload": payload,
                    },
                )
            fields = [
                {"name": "Message-ID", "value": m.internet_message_id},
                {"name": "From", "value": m.sender.address},
                {"name": "To", "value": m.to_recipients[0].address},
            ]
            if m.direct_parent_id and "In-Reply-To" in headers:
                fields.append({"name": "In-Reply-To", "value": m.direct_parent_id})
            items.append(
                {
                    "id": m.provider_message_id,
                    "historyId": "10",
                    "labelIds": labels,
                    "threadId": "alpha",
                    "internalDate": str(int(m.received_at_utc.timestamp() * 1000)),
                    "snippet": m.body_preview,
                    "payload": {"headers": fields},
                }
            )
        assert url == f"{THREADS_URL}/alpha" and "References" not in headers
        reads.append("review" if "In-Reply-To" in headers else "sync")
        return httpx.Response(200, json={"id": "alpha", "messages": items})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        login = Login()
        reader = GmailProvider(login, GmailClient(http, login))
        await reader.connect()
        await ThreadService(session, reader).check(account)
        assert reads == ["sync"]
        result = await verify_reply(session, reader, task_id=ids["slides"], approved=True)
        if conflicting_alternative:
            assert result is None and not await session.scalar(select(ReplyEvidenceTable))
            assert reads == ["sync", "review", "m1", "m2"]
            # The ordinary Gmail reader still prefers the short plain rendition.
            display = await reader.fetch_message_body(REPLY.provider_message_id)
            assert display.source is BodySource.PLAIN and display.text == "Yes, agreed."
            assert not display.single_plain_part
            return
        assert result and result.deadline_date == date(2027, 1, 11)
        assert reads == ["sync", "review", "m1", "m2", "review"]
        await ThreadService(session, reader).check(account)
        assert reads[-1] == "sync"
        assert (result,) == await confirmed_deadlines(
            session, provider=ProviderKind.GMAIL, account_id="A", task_id=ids["slides"]
        )


class Review(Mail):
    partial: bool = False
    changed: bool = False
    truncated: bool = False
    switch: bool = False
    calls: int = 0

    async def fetch_thread(
        self, provider_thread_id: str, *, review_reply: bool = False
    ) -> ThreadSnapshot:
        self.calls += 1
        assert review_reply and provider_thread_id == "alpha"
        return ThreadSnapshot(
            messages=tuple(self.pages[0]),
            complete=not (self.partial or self.changed and self.calls > 1),
        )

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
        body = await super().fetch_message_body(provider_message_id)
        if self.switch:
            self.key = "B"
        return body.model_copy(update={"extraction_truncated": self.truncated})


async def prepared(
    session: AsyncSession,
    question: NormalizedMessage = QUESTION,
    reply: NormalizedMessage = REPLY,
) -> tuple[str, Review, int]:
    account, ids = await seed(session, CASE["initial_tasks"])
    await MessageRepository(session).upsert_messages(account.id, [question, reply])
    await set_coverage(session, account.id, ["alpha"], complete=True)
    await session.commit()
    mail = Review("A", [question, reply], {"m1": question.body_preview, "m2": reply.body_preview})
    return ids["slides"], mail, account.id


async def test_read_only_context_and_manual_reset(session: AsyncSession) -> None:
    key, mail, _ = await prepared(session)
    assert await verify_reply(session, mail, task_id=key, approved=False) is None
    assert mail.calls == 0
    for _ in range(2):
        result = await verify_reply(session, mail, task_id=key, approved=True)
        assert result and result.deadline_date == date(2027, 1, 11)
        assert result.question.excerpts == ("Alpha slides", "January 11, 2027")
        assert result.reply.excerpts == ("agreed",)
    assert len(list(await session.scalars(select(ReplyEvidenceTable)))) == 1
    assert not (await task_evidence(session, key, identity("A"))).changes
    card = await task_evidence(session, key, identity("A"), reply_evidence=True)
    assert card.accepted.day == date(2027, 1, 8) and card.revision == 1
    (change,) = card.changes
    assert change.agreement and change.value.day == date(2027, 1, 11)
    assert [source.message_id for source in change.sources] == ["m1", "m2"]
    for provider, account in [(ProviderKind.MICROSOFT, "A"), (ProviderKind.GMAIL, "B")]:
        assert not await confirmed_deadlines(
            session, provider=provider, account_id=account, task_id=key
        )
    await forget_review(session, key)
    assert not (await task_evidence(session, key, identity("A"), reply_evidence=True)).changes
    assert mail.reads == 4


@pytest.mark.parametrize("discard_on", [1, 2])
async def test_fresh_discard_of_task_source_stops_review(
    session: AsyncSession, discard_on: int
) -> None:
    class Discard(Review):
        async def fetch_thread(
            self, provider_thread_id: str, *, review_reply: bool = False
        ) -> ThreadSnapshot:
            snapshot = await super().fetch_thread(provider_thread_id, review_reply=review_reply)
            if self.calls == discard_on:
                return replace(snapshot, discarded_ids=frozenset({"source-slides"}))
            return snapshot

    key, mail, _ = await prepared(session)
    assert await verify_reply(session, mail, task_id=key, approved=True)
    fresh = Discard("A", mail.pages[0], mail.texts)
    assert not await verify_reply(session, fresh, task_id=key, approved=True)
    assert fresh.calls == discard_on and fresh.reads == (0 if discard_on == 1 else 2)
    async with AsyncSession(bind=session.bind) as reopened:
        assert not await reopened.scalar(select(ReplyEvidenceTable))
        card = await task_evidence(reopened, key, identity("A"), reply_evidence=True)
        assert card.coverage == "partial" and not card.changes
        assert card.accepted.day == date(2027, 1, 8) and card.revision == 1


@pytest.mark.parametrize(
    ("title", "subject", "accepted"),
    [
        ("Prepare NEW Alpha slides", "old Alpha slides", False),
        ("Prepare old Alpha slides", "new Alpha slides", False),
        ("Prepare Alpha slides", "Alpha slides review", False),
        ("Prepare NEW Alpha slides", "new Alpha slides", True),
        ("Schedule Alpha slides review", "Alpha slides review", True),
    ],
)
async def test_request_must_match_the_complete_object(
    session: AsyncSession, title: str, subject: str, accepted: bool
) -> None:
    question = f"Can we move the {subject} to January 11, 2027?"
    key, mail, _ = await prepared(session, QUESTION.model_copy(update={"body_preview": question}))
    task = await session.scalar(select(ActionTable).where(ActionTable.public_id == key))
    assert task
    task.title = title
    await session.commit()
    result = await verify_reply(session, mail, task_id=key, approved=True)
    if accepted:
        assert result and result.deadline_date == date(2027, 1, 11)
        assert result.question.excerpts[0] == subject
    else:
        assert result is None and mail.calls == mail.reads == 0
        assert not await session.scalar(select(ReplyEvidenceTable))


async def test_receipt_survives_display_only_refresh_across_sessions(session: AsyncSession) -> None:
    key, mail, account = await prepared(session)
    verified = await verify_reply(session, mail, task_id=key, approved=True)
    assert verified
    updated = REPLY.model_copy(
        update={
            "sender": REPLY.sender.model_copy(update={"name": "Project lead"}),
            "is_read": not REPLY.is_read,
            "is_starred": not REPLY.is_starred,
        }
    )
    async with AsyncSession(bind=session.bind) as refresh:
        await MessageRepository(refresh).upsert_messages(account, [updated])
        await refresh.commit()
    async with AsyncSession(bind=session.bind) as reopened:
        assert (verified,) == await confirmed_deadlines(
            reopened, provider=ProviderKind.GMAIL, account_id="A", task_id=key
        )
        card = await task_evidence(reopened, key, identity("A"), reply_evidence=True)
        assert card.can_summarize and len(card.changes) == 1 and card.changes[0].agreement
        assert mail.reads == 2


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        ("Can we move it to January 11, 2027?", "Yes, agreed."),
        ("Can we move the slides and report to January 11, 2027?", "Yes, agreed."),
        ("Can we move slides to February 31, 2027?", "Yes, agreed."),
        ("Can we move slides to January 11, 2027? Or Tuesday?", "Yes, agreed."),
        (QUESTION.body_preview, "Yes, agreed. Unless the budget changes."),
        (QUESTION.body_preview, "Not agreed."),
        (QUESTION.body_preview, "Yes, agreed?\nOn Monday, the owner wrote:"),
        ("Can we move " + "a" * 161 + " to January 11, 2027?", "Yes, agreed."),
    ],
)
async def test_only_one_specific_supported_change(
    session: AsyncSession, question: str, answer: str
) -> None:
    key, mail, _ = await prepared(
        session,
        QUESTION.model_copy(update={"body_preview": question}),
        REPLY.model_copy(update={"body_preview": answer}),
    )
    assert not await verify_reply(session, mail, task_id=key, approved=True)
    assert mail.calls == 0


@pytest.mark.parametrize(
    "problem",
    [
        "partial",
        "changed",
        "switch",
        "wrong_thread",
        "duplicate",
        "missing_edge",
        "old",
        "other_account",
        "unknown",
        "truncated",
        "omitted_clause",
        "changed_parent",
        "version",
    ],
)
async def test_no_chronology_fallback_or_incomplete_evidence(
    session: AsyncSession, problem: str
) -> None:
    key, mail, _ = await prepared(session)
    if problem in {"partial", "changed", "switch", "truncated"}:
        setattr(mail, problem, True)
    elif problem == "duplicate":
        duplicate = QUESTION.model_copy(
            update={
                "provider_message_id": "duplicate",
                "received_at_utc": QUESTION.received_at_utc - timedelta(hours=1),
            }
        )
        mail.pages[0].insert(0, duplicate)
    elif problem == "omitted_clause":
        mail.texts["m2"] += " Correction, no."
    elif problem == "changed_parent":
        mail.texts["m1"] += " Can you also move the report?"
    elif problem == "other_account":
        mail.key = "B"
    else:
        changes: dict[str, dict[str, object]] = {
            "wrong_thread": {"conversation_id": "beta"},
            "missing_edge": {"direct_parent_id": None},
            "old": {"received_at_utc": QUESTION.received_at_utc},
            "unknown": {"provider_revision": None},
            "version": {"provider_revision": "wrong"},
        }
        mail.pages[0][1] = REPLY.model_copy(update=changes[problem])
    assert not await verify_reply(session, mail, task_id=key, approved=True)
    assert not await session.scalar(select(ReplyEvidenceTable))
    if problem in {"missing_edge", "wrong_thread", "duplicate", "old", "other_account"}:
        assert mail.reads == 0


@pytest.mark.parametrize(
    "problem",
    ["no_sent_label", "wrong_owner", "wrong_recipient", "same_time", "excluded", "ambiguous"],
)
async def test_local_gate_before_body_access(session: AsyncSession, problem: str) -> None:
    changes: dict[str, dict[str, object]] = {
        "no_sent_label": {"is_sent": False},
        "wrong_owner": {"sender": EmailContact(address="stranger@example.com")},
        "wrong_recipient": {"to_recipients": ()},
        "same_time": {"received_at_utc": REPLY.received_at_utc},
    }
    key, mail, _ = await prepared(session, QUESTION.model_copy(update=changes.get(problem, {})))
    if problem == "excluded":
        await PreferencesService(session).save(
            PreferencesEdit(excluded_senders=("lead@example.com",)), 0
        )
    elif problem == "ambiguous":
        other = await session.scalar(select(ActionTable).where(ActionTable.public_id != key))
        assert other
        other.title = "Print Alpha slides"
        await session.commit()
    assert not await verify_reply(session, mail, task_id=key, approved=True)
    assert mail.reads == 0


async def test_refuse_moved_task_source_and_new_owner_alias(session: AsyncSession) -> None:
    class Alias(Review):
        async def current_account(self) -> AccountIdentity:
            return identity("A").model_copy(update={"account_addresses": ("lead@example.com",)})

    key, mail, account = await prepared(session)
    alias = Alias("A", mail.pages[0], mail.texts)
    assert not await verify_reply(session, alias, task_id=key, approved=True)
    assert alias.calls == 0
    source = await MessageRepository(session).get_by_provider_message_id(account, "source-slides")
    assert source
    source.conversation_id = "different-thread"
    await session.commit()
    assert not await verify_reply(session, mail, task_id=key, approved=True)
    assert mail.calls == 0


async def test_revision_change_during_second_read_aborts(session: AsyncSession) -> None:
    key, mail, _ = await prepared(session)

    class Edit(Review):
        async def fetch_thread(
            self, provider_thread_id: str, *, review_reply: bool = False
        ) -> ThreadSnapshot:
            snapshot = await super().fetch_thread(provider_thread_id, review_reply=review_reply)
            if self.calls == 2:
                async with AsyncSession(bind=session.bind) as editor:
                    task = await editor.scalar(
                        select(ActionTable).where(ActionTable.public_id == key)
                    )
                    assert task
                    task.revision += 1
                    await editor.commit()
            return snapshot

    race = Edit("A", mail.pages[0], mail.texts)
    assert not await verify_reply(session, race, task_id=key, approved=True)
    assert race.reads == 2
    assert not await session.scalar(select(ReplyEvidenceTable))


@pytest.mark.parametrize(
    "change",
    ["owner_edit", "question", "reply", "remove", "incomplete", "later", "excluded", "omitted"],
)
async def test_recheck_on_every_read(session: AsyncSession, change: str) -> None:
    key, mail, account = await prepared(session)
    assert await verify_reply(session, mail, task_id=key, approved=True)
    messages = MessageRepository(session)
    if change == "owner_edit":
        row = await session.scalar(select(ActionTable).where(ActionTable.public_id == key))
        assert row
        row.revision += 1
    elif change in {"question", "reply"}:
        changed = QUESTION if change == "question" else REPLY
        await messages.upsert_messages(
            account, [changed.model_copy(update={"provider_revision": "2"})]
        )
    elif change == "incomplete":
        await set_coverage(session, account, ["alpha"], complete=False)
    elif change == "excluded":
        await PreferencesService(session).save(
            PreferencesEdit(excluded_senders=("lead@example.com",)), 0
        )
    elif change == "remove":
        await messages.confirm_discard(account, ["m1"])
    elif change == "omitted":
        owner = await session.get(AccountTable, account)
        assert owner
        await reconcile_support(
            session,
            owner,
            "alpha",
            QUESTION.received_at_utc - timedelta(days=1),
            {"m2"},
            frozenset(),
        )
    else:
        later = REPLY.model_copy(
            update={
                "provider_message_id": "m3",
                "received_at_utc": REPLY.received_at_utc + timedelta(hours=1),
                "body_preview": "Scratch that.",
            }
        )
        await messages.upsert_messages(account, [later])
    await session.commit()
    assert not await confirmed_deadlines(
        session, provider=ProviderKind.GMAIL, account_id="A", task_id=key
    )
    if change in {"question", "reply", "remove", "omitted"}:
        assert not await session.scalar(select(ReplyEvidenceTable))


def test_cli_review_restore_forget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "local.sqlite3"

    async def create() -> tuple[str, Review, int]:
        async with migrated_database(path) as database, database.session() as session:
            return await prepared(session)

    key, reader, _ = asyncio.run(create())

    @asynccontextmanager
    async def provider(settings: Settings, *, silent_only: bool) -> AsyncIterator[Review]:
        assert settings.reply_evidence and silent_only
        yield reader

    monkeypatch.setattr(gmail, "gmail_provider", provider)
    args = ["verify-reply", key, "--database", str(path)]
    monkeypatch.setenv("MAILBRIEF_REPLY_EVIDENCE", "false")
    assert gmail.main([*args, "--review"]) == 3
    assert reader.calls == 0
    monkeypatch.setenv("MAILBRIEF_REPLY_EVIDENCE", "true")
    assert gmail.main([*args, "--review"]) == 0
    archive, copy = tmp_path / "verified.zip", tmp_path / "copy.sqlite3"
    create_backup(path, archive)
    restore_backup(archive, copy)
    assert query(copy, "SELECT count(*) FROM reply_evidence") == [(0,)]
    assert query(path, "SELECT count(*) FROM reply_evidence") == [(1,)]
    assert query(copy, "SELECT count(*) FROM actions WHERE revision=1") == [(2,)]
    monkeypatch.setenv("MAILBRIEF_REPLY_EVIDENCE", "false")
    assert gmail.main([*args, "--forget"]) == 0
    assert reader.calls == 2
    assert query(path, "SELECT count(*) FROM reply_evidence") == [(0,)]
    output = capsys.readouterr().out
    assert "Verified both sources" in output
    for private in (key, "Alpha", "agreed", "example.com"):
        assert private not in output
