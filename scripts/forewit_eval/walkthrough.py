"""Run from the repository root with the development environment activated.

    python -m scripts.forewit_eval.walkthrough

Only the bundled two_changes scenario is read. Mail and inference are scripted.
The desktop brief, validation, cache, proposals and owner decisions run on a
temporary SQLite database. No account, credentials, model or network required.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from pydantic import HttpUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.config import Settings
from mailbrief.domain.actions import ActionStatus, ProposalState
from mailbrief.domain.analysis import (
    AnalysisCandidate,
    AnalysisCategory,
    AnalysisRequest,
    AnalysisResponse,
    FollowUpCandidate,
    FollowUpKind,
)
from mailbrief.domain.bodies import BodySource, MessageBody
from mailbrief.domain.briefs import BriefStatus, TransmissionPreview
from mailbrief.domain.messages import (
    AccountIdentity,
    EmailContact,
    MessagePage,
    NormalizedMessage,
    ProviderKind,
)
from mailbrief.ports.dispatch import before_attempt
from mailbrief.ports.threads import ThreadSnapshot
from mailbrief.services.actions import ActionService
from mailbrief.services.brief import compose_brief
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.actions import ActionRepository
from mailbrief.storage.database import Database
from mailbrief.storage.repositories import AccountRepository, AnalysisRepository, MessageRepository
from mailbrief.storage.tables import ActionTable, AnalysisTable

DATA = json.loads(Path(__file__).with_name("Forewit_Task_Scenarios.json").read_bytes())
CASE = next(case for case in DATA["cases"] if case["id"] == "two_changes")
(REPLY,) = CASE["stream"]
# Two distractors from the same thread. These extend the walkthrough only, leaving
# the original regression fixture and the two-task delivery demo unchanged.
DISTRACTORS = [
    {**CASE["initial_tasks"][0], "id": key, "title": f"Prepare Alpha {key}", "due": day}
    for key, day in (("report", "2027-01-06"), ("invoice", "2027-01-07"))
]
ZONE = DATA["conventions"]["time_zone"]
OWNER = AccountIdentity(
    provider=ProviderKind.GMAIL,
    provider_account_id=REPLY["account"],
    email_address=DATA["conventions"]["owner_email"],
)
SOURCE = datetime(2027, 1, 1, 14, tzinfo=UTC)
NOW = datetime.fromisoformat(REPLY["received"]).astimezone(UTC)


def message(key: str, thread: str, received: datetime) -> NormalizedMessage:
    return NormalizedMessage(
        provider=OWNER.provider,
        provider_account_id=OWNER.provider_account_id,
        provider_message_id=key,
        provider_revision="1",
        labels_known=True,
        label_fingerprint="inbox",
        conversation_id=thread,
        subject="Re: Alpha project",
        sender=EmailContact(address=REPLY["from"]),
        received_at_utc=received,
        is_read=False,
        has_attachments=False,
        web_link=HttpUrl(f"https://mail.example.com/{key}"),
    )


class Mail:
    provider_kind = OWNER.provider
    reply = message(REPLY["id"], REPLY["thread"], NOW)

    def __init__(self) -> None:
        self.reads = 0

    async def connect(self) -> AccountIdentity:
        return OWNER

    async def current_account(self) -> AccountIdentity:
        return OWNER

    async def disconnect(self) -> None:
        pass

    async def iter_message_pages(
        self,
        *,
        range_start_utc: datetime,
        range_end_utc: datetime,
        continuation: str | None = None,
    ) -> AsyncIterator[MessagePage]:
        assert range_start_utc <= NOW < range_end_utc and continuation is None
        yield MessagePage(page_number=1, messages=(self.reply,))

    async def fetch_thread(self, provider_thread_id: str) -> ThreadSnapshot:
        assert provider_thread_id == self.reply.conversation_id
        return ThreadSnapshot(messages=(self.reply,))

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
        assert provider_message_id == self.reply.provider_message_id
        self.reads += 1
        return MessageBody(
            provider_message_id=provider_message_id,
            provider_account_id=OWNER.provider_account_id,
            provider_revision=self.reply.provider_revision,
            labels_known=True,
            label_fingerprint=self.reply.label_fingerprint,
            text=REPLY["text"],
            source=BodySource.PLAIN,
        )


class Inference:
    """Supply untrusted candidates. The app decides whether and where each one belongs."""

    provider_name = "synthetic"
    model_name = "walkthrough"
    prompt_version = "fixture-1"
    privacy_notice = "This synthetic analysis runs in memory."

    def __init__(self) -> None:
        self.requests_sent = 0

    async def credentials_available(self) -> bool:
        return True

    async def analyze(self, requests: Sequence[AnalysisRequest]) -> AnalysisResponse:
        await before_attempt()
        self.requests_sent += 1
        (request,) = requests
        assert request.body_text == REPLY["text"]
        candidate = AnalysisCandidate(
            message_key=request.message_key,
            category=AnalysisCategory.INFORMATION,
            summary="The slides were cancelled. The budget is now due January 11.",
            action_required=False,
            action_text=None,
            deadline_text=None,
            deadline_date=None,
            deadline_time=None,
            stated_timezone=None,
            confidence=1.0,
            evidence="only",
            events=(
                FollowUpCandidate(
                    kind=FollowUpKind.CANCELLED, object_text="slides", evidence="Cancel the slides"
                ),
                FollowUpCandidate(
                    kind=FollowUpKind.NEW_DEADLINE,
                    object_text="budget",
                    evidence="due January 11, 2027",
                    deadline_text="January 11, 2027",
                    deadline_date="2027-01-11",
                ),
            ),
        )
        return AnalysisResponse(candidates=(candidate,))


class FixtureConsent:
    async def confirm(self, preview: TransmissionPreview) -> bool:
        return preview.provider_name == "synthetic" and preview.message_count == 1


async def seed(
    session: AsyncSession, *, report: Callable[[str], None] = print, four_tasks: bool = False
) -> dict[str, str]:
    account = await AccountRepository(session).upsert(OWNER)
    actions = ActionRepository(session)
    ids = {}
    for task in [*CASE["initial_tasks"], *(DISTRACTORS if four_tasks else [])]:
        key = task["id"]
        ids[key] = str(uuid5(NAMESPACE_URL, f"forewit.test/{key}"))
        action = await actions.add_action(
            ActionTable(
                public_id=ids[key],
                title=task["title"],
                ownership="mine",
                status=task["status"],
                revision=task["revision"],
                deadline_precision="date",
                deadline_text=task["due"],
                deadline_origin="email",
                deadline_date=date.fromisoformat(task["due"]),
                deadline_timezone=ZONE,
                created_at_utc=SOURCE,
                updated_at_utc=SOURCE,
            )
        )
        original = message(f"source-{key}", task["thread"], SOURCE)
        (stored,) = await MessageRepository(session).upsert_messages(account.id, [original])
        await actions.add_source(action.id, stored, account)
        report(f'   "{action.title}" is open and due {action.deadline_date}.')
    await session.commit()
    return ids


async def generate(
    session: AsyncSession, *, warm: bool, report: Callable[[str], None] = print
) -> None:
    mail, model = Mail(), Inference()
    brief = compose_brief(
        session,
        mail,
        model,
        Settings.model_construct(
            ai_early_reuse=True, ai_batch_size=5, ai_body_character_limit=4000
        ),
        consent_gate=FixtureConsent(),
        clock=lambda: NOW,
    )
    result = await brief.generate(tz_key=ZONE)
    assert result.status is BriefStatus.SAVED and result.coverage
    assert (mail.reads, model.requests_sent, result.stats.preflight_hits) == (
        (0, 0, 1) if warm else (1, 1, 0)
    )
    assert result.proposals_created == (0 if warm else 2)
    report(
        f"   Body reads {mail.reads} | Scripted model calls {model.requests_sent} | "
        f"Verified hits {result.stats.preflight_hits} | New proposals {result.proposals_created}"
    )


async def walkthrough(path: Path) -> None:
    database = Database.from_path(path)
    try:
        await database.create_schema_for_tests()
        async with database.session() as session:
            print("1. Start with four synthetic tasks from the same thread.")
            ids = await seed(session, four_tasks=True)
            print(f'\n2. Generate a cold brief for {REPLY["id"]}.\n   "{REPLY["text"]}"')
            await generate(session, warm=False)
            row = (await session.scalars(select(AnalysisTable))).one()
            analysis = AnalysisRepository.to_domain(row, message_key=REPLY["id"])
            assert row.events_json and len(analysis.events) == 2
            excerpts = row.events_json["excerpts"]
            assert isinstance(excerpts, list)
            retained = len(analysis.evidence) + sum(map(len, excerpts))
            limit = (4 * len(REPLY["text"]) - 1) // 5
            assert retained == 47 and limit == 50
            print(f"   Retained {retained} of {limit} allowed excerpt characters.")
            for event in analysis.events:
                print(
                    f'   {event.kind.value} | Object "{event.object_text}" '
                    f'| Evidence "{event.evidence}"'
                )

        async with database.session() as session:
            print("\n3. Repeat the unchanged brief in a fresh session.")
            await generate(session, warm=True)
            proposals = ProposalService(session, clock=lambda: NOW)
            pending = await proposals.pending()
            assert len(pending) == 2 and all(p.provider_message_id == REPLY["id"] for p in pending)
            budget = next(p for p in pending if p.action_public_id == ids["budget"])
            slides = next(p for p in pending if p.action_public_id == ids["slides"])
            assert (
                budget.kind is FollowUpKind.NEW_DEADLINE and slides.kind is FollowUpKind.CANCELLED
            )
            for proposal in pending:
                original = await ActionService(session).get(proposal.action_public_id)
                assert original.revision == proposal.action_revision
                assert original.status is ActionStatus.OPEN
                print(
                    f'   Pending for "{proposal.action_title}" from {proposal.provider_message_id}.'
                )

            print("\n4. Apply the budget deadline.")
            changed = await proposals.apply(budget.id, budget.action_revision)
            assert changed.deadline_date == date(2027, 1, 11)
            assert [p.id for p in await proposals.pending()] == [slides.id]
            print(
                f"   Budget is due {changed.deadline_date}. The slides decision is still pending."
            )

            print("\n5. Dismiss the cancellation.")
            await proposals.dismiss(slides.id)
            assert not await proposals.pending()
            print("   No pending proposals remain. The slides task stays open.")

            print("\n6. Undo the budget change.")
            restored = await proposals.undo_apply(budget.id, changed.revision)
            assert restored.deadline_date == date(2027, 1, 5)
            print(f"   Budget is due {restored.deadline_date} again.")
    finally:
        await database.dispose()

    database = Database.from_path(path)
    try:
        async with database.session() as reopened:
            print("\n7. Reopen the saved database and verify both decisions.")
            proposals = ProposalService(reopened, clock=lambda: NOW)
            (remaining,) = await proposals.pending()
            assert remaining.id == budget.id and remaining.deadline_date == changed.deadline_date
            assert (await proposals.get(slides.id)).state is ProposalState.DISMISSED
            for task in [*CASE["initial_tasks"], *DISTRACTORS]:
                action = await ActionService(reopened).get(ids[task["id"]])
                assert action.status is ActionStatus.OPEN
                assert action.deadline_date == date.fromisoformat(task["due"])
                if task in DISTRACTORS:
                    assert action.revision == task["revision"] and not action.proposals
                print(f'   "{action.title}" is open and due {action.deadline_date}.')
            print("   The budget proposal is pending. The slides cancellation is still dismissed.")
    finally:
        await database.dispose()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="forewit-walkthrough-") as folder:
        asyncio.run(walkthrough(Path(folder) / "example.sqlite3"))
    print("\nWalkthrough passed. The temporary database was removed.")
